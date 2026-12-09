from types import SimpleNamespace
from unittest.mock import ANY, Mock

import pytest
from sqlalchemy import (
    Column, MetaData, Table, bindparam, create_engine, exc, text,
)

from clickhouse_sqlalchemy import types
from clickhouse_sqlalchemy.drivers.http.connector import Cursor
from clickhouse_sqlalchemy.drivers.http.transport import RequestsTransport
from tests.testcase import HttpSessionTestCase, HttpEngineTestCase
from tests.util import require_server_version


class CursorTestCase(HttpSessionTestCase, HttpEngineTestCase):
    def test_check_iter_cursor_by_session(self):
        rv = self.session.execute(
            text('SELECT number FROM system.numbers LIMIT 5')
        )
        self.assertListEqual(list(rv), [(x,) for x in range(5)])

    def test_check_iter_cursor_by_engine(self):
        with self.engine.connect() as conn:
            rv = conn.execute(
                text('SELECT number FROM system.numbers LIMIT 5')
            )
            self.assertListEqual(list(rv), [(x,) for x in range(5)])

    @require_server_version(23, 2, 1)
    def test_with_settings_in_execution_options(self):
        rv = self.session.execute(
            text("SELECT number FROM system.numbers LIMIT 5"),
            execution_options={"settings": {"final": 1}}
        )
        self.assertEqual(
            dict(rv.context.execution_options), {"settings": {"final": 1}}
        )
        self.assertListEqual(list(rv), [(x,) for x in range(5)])


def make_cursor(row_count, stream=False):
    response = (['number'], ['UInt64'], *([n] for n in range(row_count)))
    transport = Mock()
    transport.execute.side_effect = lambda *args, **kwargs: iter(response)
    cursor = Cursor(SimpleNamespace(transport=transport, _prefetch=not stream))
    cursor.execute('SELECT number FROM system.numbers')
    return cursor


@pytest.mark.parametrize('stream', (False, True))
def test_http_cursor_interleaves_fetch_methods(stream):
    cursor = make_cursor(8, stream=stream)
    assert cursor.rowcount == -1
    assert cursor.arraysize == 1
    cursor.arraysize = 4

    assert cursor.fetchone() == [0]
    assert cursor.fetchmany(2) == [[1], [2]]
    assert cursor.fetchmany(0) == []
    assert cursor.fetchone() == [3]
    assert cursor.fetchmany() == [[4]]
    assert cursor.fetchall() == [[5], [6], [7]]
    assert cursor.fetchone() is None
    assert cursor.fetchmany(3) == []
    assert cursor.fetchall() == []
    assert cursor.rowcount == -1

    cursor.execute('SELECT number FROM system.numbers')
    assert cursor.arraysize == 4
    assert cursor.fetchmany(10) == [[n] for n in range(8)]


def test_buffered_fetchmany_keeps_slice_size_semantics():
    cursor = make_cursor(5)
    assert cursor.fetchmany(-6) == []
    assert cursor.fetchmany(-2) == [[0], [1], [2]]
    assert cursor.fetchone() == [3]
    assert cursor.fetchmany(None) == [[4]]
    assert cursor.fetchall() == [[4]]
    assert cursor.fetchall() == []


def test_buffered_fetchone_does_not_shift_remaining_rows():
    class TailPopOnlyList(list):
        def pop(self, index=-1):
            assert index == -1, 'fetchone must not shift remaining rows'
            return super().pop(index)

    cursor = make_cursor(32)
    cursor._rows = TailPopOnlyList(cursor._rows)
    assert [cursor.fetchone() for _ in range(32)] == [[n] for n in range(32)]
    assert cursor.fetchone() is None


@pytest.fixture
def offline_http_connection(monkeypatch):
    engine = create_engine('clickhouse+http://clickhouse.invalid/default')
    monkeypatch.setattr(engine.dialect, 'initialize', lambda connection: None)
    execute = Mock(return_value=())
    monkeypatch.setattr(RequestsTransport, 'execute', execute)
    with engine.connect() as connection:
        yield connection, execute
    engine.dispose()


items = Table(
    'items', MetaData(), Column('id', types.Int32),
    Column('label', types.String),
)


@pytest.mark.parametrize(('statement', 'expected_sql'), (
    (items.update().where(items.c.id == bindparam('item_id')).values(
        label='new'
    ), "ALTER TABLE items UPDATE label='new' WHERE id = 1"),
    (items.delete().where(items.c.id == bindparam('item_id')),
     'ALTER TABLE items DELETE WHERE id = 1'),
))
def test_http_mutation_batch_is_rejected_but_single_executes(
    offline_http_connection, statement, expected_sql,
):
    connection, execute = offline_http_connection
    with pytest.raises(
        exc.NotSupportedError, match=r'only INSERT \.\.\. VALUES',
    ):
        connection.execute(statement, [{'item_id': 1}, {'item_id': 2}])
    execute.assert_not_called()

    connection.execute(statement, {'item_id': 1})
    execute.assert_called_once_with(expected_sql, params={'query_id': ANY})


@pytest.mark.parametrize('sql', (
    "/* outer comment /* nested */ INSERT INTO items VALUES (1) */\n"
    "ALTER TABLE items UPDATE label = 'VALUES' WHERE id = :id",
    "-- INSERT INTO items\n"
    "ALTER TABLE items DELETE WHERE label = 'VALUES' AND id = :id",
))
def test_http_text_mutation_batch_does_not_use_values_expansion(
    offline_http_connection, sql,
):
    connection, execute = offline_http_connection
    with pytest.raises(
        exc.NotSupportedError, match=r'only INSERT \.\.\. VALUES',
    ):
        connection.execute(text(sql), [{'id': 1}, {'id': 2}])
    execute.assert_not_called()


@pytest.mark.parametrize(('statement', 'sql_prefix'), (
    (items.insert(), 'INSERT INTO items (id, label) VALUES '),
    (text('# parameterized insert\n'
          'insert INTO items (id, label) VALUES (:id, :label)'),
     '# parameterized insert\ninsert INTO items (id, label) VALUES '),
))
def test_http_insert_batch_sends_one_values_statement(
    offline_http_connection, statement, sql_prefix,
):
    connection, execute = offline_http_connection
    connection.execute(statement, [
        {'id': 1, 'label': 'first'}, {'id': 2, 'label': "it's second"},
    ])
    execute.assert_called_once_with(
        sql_prefix + "(1, 'first'), (2, 'it\\'s second')",
        params={'query_id': ANY},
    )

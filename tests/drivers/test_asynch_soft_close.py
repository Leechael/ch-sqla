import asyncio
import inspect
from types import SimpleNamespace

import asynch
import pytest
import sqlalchemy.dialects
import sqlalchemy.ext.asyncio
from sqlalchemy import event, text
from sqlalchemy import exc
from sqlalchemy.engine.cursor import BufferedRowCursorFetchStrategy
from sqlalchemy.util import immutabledict

from clickhouse_sqlalchemy.drivers.asynch.base import ClickHouseDialect_asynch
from clickhouse_sqlalchemy.drivers.asynch.connector import (
    AsyncAdapt_asynch_connection,
    AsyncAdapt_asynch_cursor,
    AsyncAdapt_asynch_dbapi,
)


class _DummyCursor:
    def __init__(self):
        self.closed_calls = 0
        self.description = [('x', 'UInt8', None, None, None, None, True)]

    async def close(self):
        self.closed_calls += 1
        self.description = None


class _DummyExecuteCursor:
    def __init__(self, description, rows=(), rowcount=-1):
        self.description = description
        self.rows = list(rows)
        self.rowcount = rowcount
        self.execute_context = None
        self.fetchall_calls = 0
        self.closed_calls = 0

    async def execute(self, operation, args=None, context=None):
        self.operation = operation
        self.args = args
        self.execute_context = context
        return self.rowcount

    async def fetchall(self):
        self.fetchall_calls += 1
        if self.description is None:
            raise AssertionError('fetchall should not be called')
        return self.rows

    async def close(self):
        self.closed_calls += 1


class _DummyDriverCursor:
    def __init__(self):
        self.executemany_context = None

    async def executemany(self, operation, args=None, context=None):
        self.executemany_context = context
        return len(args)


class _UnsupportedTransactionConnection:
    async def commit(self):
        raise asynch.errors.NotSupportedError

    async def rollback(self):
        raise asynch.errors.NotSupportedError


class _TerminableConnection:
    def __init__(self):
        self.terminate_calls = 0

    def terminate(self):
        self.terminate_calls += 1


@pytest.mark.asyncio
async def test_async_soft_close_exists_and_closes_cursor():
    assert inspect.iscoroutinefunction(
        AsyncAdapt_asynch_cursor._async_soft_close
    )

    cursor = AsyncAdapt_asynch_cursor.__new__(AsyncAdapt_asynch_cursor)
    cursor._cursor = _DummyCursor()
    cursor._rows = [("a",), ("b",)]
    cursor._soft_closed_memoized = {}

    await cursor._async_soft_close()

    # _async_soft_close should NOT clear _rows - it's a "soft" close that
    # preserves already-fetched results while closing the cursor
    assert cursor._rows == [("a",), ("b",)]
    assert cursor._cursor.closed_calls == 1
    assert cursor.description == [
        ('x', 'UInt8', None, None, None, None, True)
    ]


@pytest.mark.asyncio
async def test_async_soft_close_noop_without_close():
    cursor = AsyncAdapt_asynch_cursor.__new__(AsyncAdapt_asynch_cursor)
    cursor._cursor = object()
    cursor._rows = [("a",)]
    cursor._soft_closed_memoized = {}

    await cursor._async_soft_close()

    # _rows should be preserved even when cursor has no close method
    assert cursor._rows == [("a",)]


def test_dbapi_errors_use_asynch_error_hierarchy():
    dbapi = AsyncAdapt_asynch_dbapi(asynch)

    for name in (
            'Error',
            'InterfaceError',
            'DatabaseError',
            'DataError',
            'OperationalError',
            'IntegrityError',
            'InternalError',
            'ProgrammingError',
            'NotSupportedError',
    ):
        assert getattr(dbapi, name) is getattr(asynch.errors, name)

    error = exc.DBAPIError.instance(
        'SELECT 1',
        None,
        asynch.errors.NetworkError('connection lost'),
        dbapi.Error,
    )
    assert isinstance(error, exc.OperationalError)


def test_dialect_recognizes_disconnect_error_chain():
    dialect = ClickHouseDialect_asynch()

    for error in (
            asynch.errors.NetworkError('connection lost'),
            asynch.errors.SocketTimeoutError('timed out'),
    ):
        assert dialect.is_disconnect(error, None, None) is True

    wrapper = RuntimeError('query failed')
    wrapper.__cause__ = asynch.errors.NetworkError('connection lost')
    assert dialect.is_disconnect(wrapper, None, None) is True
    assert dialect.is_disconnect(
        ValueError('query failed'), None, None,
    ) is False


@pytest.mark.parametrize(
    'options, connection_settings, expected_block_size',
    [
        ({'settings': None}, {}, 1000),
        ({'max_row_buffer': None}, {}, 1000),
        ({'max_row_buffer': None}, {'max_block_size': 2}, 2),
        (
            {'max_row_buffer': None, 'settings': {'max_block_size': 3}},
            {'max_block_size': 2},
            3,
        ),
        (
            {
                'max_row_buffer': None,
                'settings': {'max_block_size': 3},
                'max_block_size': 4,
            },
            {'max_block_size': 2},
            4,
        ),
        ({'max_row_buffer': 5}, {}, 5),
    ],
)
def test_asynch_stream_execution_context_options(
    options, connection_settings, expected_block_size,
):
    original_settings = dict(options.get('settings') or {})
    cursor = SimpleNamespace(fetchmany=lambda size: [])
    dialect = ClickHouseDialect_asynch()
    context = dialect.execution_ctx_cls()
    context.execution_options = immutabledict(options)
    context._dbapi_connection = SimpleNamespace(
        cursor=lambda server_side=False: cursor,
        driver_connection=SimpleNamespace(
            _connection=SimpleNamespace(settings=connection_settings),
        ),
    )

    assert context.create_server_side_cursor() is cursor
    assert context.execution_options['max_block_size'] == expected_block_size
    settings = context.execution_options['settings']
    assert settings == original_settings
    assert settings is not options.get('settings')
    assert (options.get('settings') or {}) == original_settings
    BufferedRowCursorFetchStrategy(cursor, context.execution_options)


def test_connect_uses_asynch_connection_constructor():
    dbapi = AsyncAdapt_asynch_dbapi(asynch)

    connection = dbapi.connect(
        'clickhouse://default:@localhost/test',
        settings={'async_insert': 1, 'wait_for_async_insert': 1},
    )

    assert isinstance(connection._connection, asynch.connection.Connection)


def test_terminate_delegates_to_asynch_connection():
    dbapi = AsyncAdapt_asynch_dbapi(asynch)
    driver_connection = _TerminableConnection()
    connection = AsyncAdapt_asynch_connection(dbapi, driver_connection)

    connection.terminate()
    connection.terminate()

    assert ClickHouseDialect_asynch.has_terminate is True
    assert driver_connection.terminate_calls == 2


@pytest.mark.asyncio
async def test_commit_and_rollback_ignore_not_supported():
    dbapi = AsyncAdapt_asynch_dbapi(asynch)
    connection = AsyncAdapt_asynch_connection(
        dbapi,
        _UnsupportedTransactionConnection(),
    )

    assert await connection._commit_async() is None
    assert await connection._rollback_async() is None


@pytest.mark.asyncio
async def test_executemany_passes_context_to_asynch_cursor():
    driver_cursor = _DummyDriverCursor()
    cursor = AsyncAdapt_asynch_cursor.__new__(AsyncAdapt_asynch_cursor)
    cursor._cursor = driver_cursor
    cursor._adapt_connection = AsyncAdapt_asynch_connection(None, None)
    context = SimpleNamespace(
        execution_options={
            'settings': {
                'async_insert': 1,
                'wait_for_async_insert': 1,
            },
        },
    )

    rowcount = await cursor._executemany_async(
        'INSERT INTO test VALUES',
        [{'x': 1}, {'x': 2}],
        context,
    )

    assert rowcount == 2
    assert driver_cursor.executemany_context is context


@pytest.mark.asyncio
async def test_execute_does_not_fetch_without_result_set():
    for no_result_description in (None, []):
        driver_cursor = _DummyExecuteCursor(
            description=no_result_description,
            rowcount=-1,
        )
        cursor = AsyncAdapt_asynch_cursor.__new__(AsyncAdapt_asynch_cursor)
        cursor._cursor = driver_cursor
        cursor._rows = [("stale",)]
        cursor._adapt_connection = AsyncAdapt_asynch_connection(None, None)
        cursor._soft_closed_memoized = {}
        context = SimpleNamespace(execution_options={})

        rowcount = await cursor._execute_async(
            'DROP TABLE IF EXISTS test',
            None,
            context,
        )

        assert rowcount == -1
        assert cursor._rows == []
        assert cursor.description is None
        assert driver_cursor.fetchall_calls == 0
        assert driver_cursor.execute_context is context


@pytest.mark.asyncio
async def test_async_soft_close_normalizes_empty_description():
    driver_cursor = _DummyExecuteCursor(description=[])
    cursor = AsyncAdapt_asynch_cursor.__new__(AsyncAdapt_asynch_cursor)
    cursor._cursor = driver_cursor
    cursor._rows = []
    cursor._soft_closed_memoized = {}

    await cursor._async_soft_close()

    assert cursor.description is None


@pytest.mark.asyncio
async def test_execute_prefetches_when_result_set_available():
    description = [('number', 'UInt64', None, None, None, None, True)]
    driver_cursor = _DummyExecuteCursor(
        description=description,
        rows=[(1,), (2,)],
        rowcount=2,
    )
    cursor = AsyncAdapt_asynch_cursor.__new__(AsyncAdapt_asynch_cursor)
    cursor._cursor = driver_cursor
    cursor._rows = []
    cursor._adapt_connection = AsyncAdapt_asynch_connection(None, None)
    context = SimpleNamespace(execution_options={})

    rowcount = await cursor._execute_async(
        'SELECT number FROM system.numbers LIMIT 2',
        None,
        context,
    )

    assert rowcount == 2
    assert cursor._rows == [(1,), (2,)]
    assert driver_cursor.fetchall_calls == 1
    assert driver_cursor.execute_context is context


class _StreamingProtocol:
    def __init__(self):
        self.connected = True
        self.is_query_executing = False
        self.completed_execute = False
        self.failure = None
        self.cancel_calls = 0
        self.drain_calls = 0

    def fail_at(self, phase):
        if self.failure is not None and self.failure.phase == phase:
            failure, self.failure = self.failure, None
            self.connected = failure.connected
            self.is_query_executing = failure.executing
            raise failure.error

    async def send_cancel(self):
        self.cancel_calls += 1
        self.fail_at('cancel')

    async def packet_generator(self):
        self.drain_calls += 1
        self.fail_at('drain')
        yield object()
        self.is_query_executing = False


class _StreamingCursor(_DummyExecuteCursor):
    def __init__(self, protocol):
        super().__init__([('number', 'UInt64', None, None, None, None, True)])
        self.protocol = protocol
        self.arraysize = 1

    async def __aenter__(self):
        return self

    async def execute(self, operation, args=None, context=None):
        assert self.protocol.connected and not self.protocol.is_query_executing
        self.rows = [(42,)]
        if context.execution_options.get('stream_results'):
            self.protocol.is_query_executing = not (
                self.protocol.completed_execute
            )
            if self.protocol.completed_execute:
                self.rows = []
        self.protocol.fail_at('execute')
        return len(self.rows)

    async def fetchmany(self, size=None):
        if not self.rows:
            self.protocol.fail_at('fetch')
            self.protocol.is_query_executing = False
        return [self.rows.pop(0) for _ in range(min(size, len(self.rows)))]


class _StreamingDriver(_TerminableConnection):
    settings = {}

    def __init__(self):
        super().__init__()
        self._connection = _StreamingProtocol()

    @property
    def connected(self):
        return self._connection.connected

    @property
    def is_query_executing(self):
        return self._connection.is_query_executing

    def cursor(self):
        return _StreamingCursor(self._connection)

    def terminate(self):
        super().terminate()
        self._connection.connected = False
        self._connection.is_query_executing = False

    async def close(self):
        self._connection.connected = False
        self._connection.is_query_executing = False


@pytest.fixture
def streaming_engine(monkeypatch):
    connections = []
    dbapi = AsyncAdapt_asynch_dbapi(asynch)

    def create():
        adapter = AsyncAdapt_asynch_connection(dbapi, _StreamingDriver())
        connections.append(adapter)
        return adapter

    monkeypatch.setitem(
        sqlalchemy.dialects.registry.impls, 'clickhouse.asynch',
        lambda: ClickHouseDialect_asynch,
    )
    monkeypatch.setattr(
        ClickHouseDialect_asynch, 'initialize', lambda self, connection: None
    )
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        'clickhouse+asynch://', creator=create, pool_size=1, max_overflow=0,
    )
    return engine, connections


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['execute', 'fetch'])
@pytest.mark.parametrize(
    'error, connected, executing, invalidated',
    [
        pytest.param(
            asynch.errors.ServerException('query rejected'),
            True, False, False, id='clean-server-error',
        ),
        pytest.param(
            asynch.errors.ServerException('connection already closed'),
            False, False, True, id='disconnected-server-error',
        ),
        pytest.param(
            asynch.errors.ServerException('query still executing'),
            True, True, True, id='in-flight-server-error',
        ),
        pytest.param(
            asynch.errors.UnexpectedPacketFromServerError('invalid packet'),
            True, True, True, id='protocol-error',
        ),
        pytest.param(
            ValueError('packet decode failed'),
            True, True, True, id='decode-error',
        ),
        pytest.param(
            asynch.errors.NetworkError('broken transport'),
            True, False, True, id='network-error',
        ),
        pytest.param(
            asyncio.CancelledError(), True, False, True, id='cancelled',
        ),
    ],
)
async def test_stream_error_connection_state(
    streaming_engine, phase, error, connected, executing, invalidated,
):
    engine, connections = streaming_engine
    try:
        async with engine.connect() as connection:
            adapter = connections[0]
            driver = adapter._connection
            driver._connection.failure = SimpleNamespace(
                phase=phase, error=error, connected=connected,
                executing=executing,
            )
            expected = (
                exc.DBAPIError if isinstance(error, asynch.errors.Error)
                else type(error)
            )
            with pytest.raises(expected) as err:
                result = await connection.stream(text('SELECT 1'))
                await result.fetchmany(2)

            if isinstance(err.value, exc.DBAPIError):
                assert err.value.orig is error
                assert err.value.connection_invalidated == invalidated
            else:
                assert err.value is error
            assert adapter._streaming_cursor is None
            assert connection.invalidated == invalidated
            assert driver.connected != invalidated
            if invalidated:
                assert driver.terminate_calls > 0
            else:
                assert driver.terminate_calls == 0
                assert await connection.scalar(text('SELECT 42')) == 42

        async with engine.connect() as connection:
            assert len(connections) == (2 if invalidated else 1)
            assert await connection.scalar(text('SELECT 42')) == 42
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'phase, error',
    [
        ('cancel', asynch.errors.NetworkError('cancel failed')),
        ('drain', asynch.errors.UnexpectedPacketFromServerError('bad packet')),
    ],
    ids=['cancel', 'drain'],
)
async def test_stream_close_invalidates_on_cleanup_failure(
    streaming_engine, phase, error,
):
    engine, connections = streaming_engine
    invalidated = []
    event.listen(
        engine.sync_engine.pool, 'invalidate',
        lambda dbapi, record, error: invalidated.append(error),
    )
    try:
        async with engine.connect() as connection:
            adapter = connections[0]
            driver = adapter._connection
            result = await connection.stream(text('SELECT 1'))
            assert driver.is_query_executing
            driver._connection.failure = SimpleNamespace(
                phase=phase, error=error, connected=True, executing=True,
            )
            await result.close()
            assert result.closed
            assert connection.invalidated
            assert invalidated == [error]
            assert not driver.connected
            assert adapter._streaming_cursor is None

        async with engine.connect() as connection:
            assert len(connections) == 2
            assert await connection.scalar(text('SELECT 42')) == 42
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_failed_stream_close_preserves_recheckout(streaming_engine):
    engine, connections = streaming_engine
    try:
        async with engine.connect() as connection:
            protocol = connections[0]._connection._connection
            protocol.failure = SimpleNamespace(
                phase='fetch', error=asynch.errors.NetworkError('read failed'),
                connected=True, executing=True,
            )
            old_result = await connection.stream(text('SELECT 1'))
            with pytest.raises(exc.OperationalError):
                await old_result.fetchmany(2)
            assert connection.invalidated
            await connection.rollback()

            async with connection.stream(text('SELECT 1')) as new_result:
                assert len(connections) == 2
                await old_result.close()
                assert not connection.invalidated
                assert (await new_result.fetchone()).number == 42
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_completed_stream_releases_owner_before_fetch(streaming_engine):
    engine, connections = streaming_engine
    owners = []
    event.listen(
        engine.sync_engine, 'after_cursor_execute',
        lambda conn, cursor, *args: owners.append(
            cursor._adapt_connection._streaming_cursor
        ),
    )
    try:
        async with engine.connect() as connection:
            adapter = connections[0]
            adapter._connection._connection.completed_execute = True
            async with connection.stream(text('SELECT 1')) as result:
                assert owners == [None]
                assert await connection.scalar(text('SELECT 42')) == 42
                assert await result.all() == []
            assert adapter._connection.terminate_calls == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_stream_retains_owner_until_cleanup(streaming_engine):
    engine, connections = streaming_engine
    try:
        async with engine.connect() as connection:
            adapter = connections[0]
            driver = adapter._connection
            async with connection.stream(text('SELECT 1')) as result:
                with pytest.raises(exc.ProgrammingError):
                    await connection.scalar(text('SELECT 42'))
                assert driver.is_query_executing
                assert (await result.fetchone()).number == 42
            assert not driver.is_query_executing
            assert driver._connection.cancel_calls == 1
            assert driver._connection.drain_calls == 1
            assert await connection.scalar(text('SELECT 42')) == 42
            assert driver.terminate_calls == 0
    finally:
        await engine.dispose()

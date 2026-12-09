import asyncio
import inspect
import struct
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import asynch
import leb128
import pytest
import pytest_asyncio
import sqlalchemy.dialects
import sqlalchemy.ext.asyncio
from asynch.proto import constants
from asynch.proto.protocol import ClientPacket, ServerPacket
from sqlalchemy import event, text
from sqlalchemy import exc
from sqlalchemy.engine.cursor import BufferedRowCursorFetchStrategy
from sqlalchemy.util import immutabledict
from sqlalchemy.util.concurrency import greenlet_spawn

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


@pytest.mark.asyncio
async def test_connect_uses_asynch_connection_constructor(native_pool):
    dbapi = AsyncAdapt_asynch_dbapi(asynch)

    connection = await greenlet_spawn(
        dbapi.connect,
        'clickhouse://default:@offline.test/test',
        settings={'async_insert': 1, 'wait_for_async_insert': 1},
    )
    try:
        assert isinstance(connection._connection, asynch.connection.Connection)
    finally:
        await greenlet_spawn(connection.close)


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


def _wire_string(value):
    return leb128.i.encode(len(value)) + value


class _PoolWire:
    """In-memory StreamWriter peer for the real asynch protocol."""

    def __init__(self):
        revision = constants.DBMS_MIN_PROTOCOL_VERSION_WITH_ADDENDUM
        self.reader = asyncio.StreamReader()
        self.transport = self
        self.writes = []
        self.closing = False
        self.waiting_for_hello = asyncio.Event()
        self.waiting_for_pong = asyncio.Event()
        self.hello = (
            bytes([ServerPacket.HELLO]) + _wire_string(b'ClickHouse')
            + b'\x18\x01' + leb128.i.encode(revision) + _wire_string(b'UTC')
            + _wire_string(b'offline') + b'\x01'
        )
        self.pong = bytes([ServerPacket.PONG])
        self.query_response = None
        self.ping_eof = False
        self.query_error = None
        self.aborts = 0

    def get_extra_info(self, name):
        return None

    def is_closing(self):
        return self.closing

    def write(self, data):
        data = bytes(data)
        self.writes.append(data)
        if len(self.writes) == 1:
            assert data[0] == ClientPacket.HELLO
            if self.hello is not None:
                self.reader.feed_data(self.hello)
            self.waiting_for_hello.set()
        elif data == bytes([ClientPacket.PING]):
            if self.ping_eof:
                self.reader.feed_eof()
            elif self.pong is not None:
                self.reader.feed_data(self.pong)
            self.waiting_for_pong.set()
        elif data and data[0] == ClientPacket.QUERY:
            if self.query_error is not None:
                self.reader.set_exception(self.query_error)
            elif self.query_response is not None:
                self.reader.feed_data(self.query_response)

    async def drain(self):
        pass

    def close(self):
        self.closing = True
        self.reader.feed_eof()

    async def wait_closed(self):
        pass

    def abort(self):
        self.aborts += 1
        self.close()


@pytest_asyncio.fixture
async def native_pool(monkeypatch):
    wires = []
    configure_next_wire = []
    attached = asyncio.Event()

    async def open_connection(*args, **kwargs):
        wire = _PoolWire()
        if configure_next_wire:
            configure_next_wire.pop(0)(wire)
        wires.append(wire)
        attached.set()
        return wire.reader, wire

    monkeypatch.setattr(asyncio, 'open_connection', open_connection)
    monkeypatch.setitem(
        sqlalchemy.dialects.registry.impls, 'clickhouse.asynch',
        lambda: ClickHouseDialect_asynch,
    )
    # Keep the real pool creator and adapter; omit only metadata queries.
    monkeypatch.setattr(
        ClickHouseDialect_asynch, 'initialize', lambda self, connection: None
    )
    return SimpleNamespace(
        wires=wires, configure=configure_next_wire.append, attached=attached,
    )


def _native_engine(**connect_args):
    return sqlalchemy.ext.asyncio.create_async_engine(
        'clickhouse+asynch://default:@offline.test/test',
        pool_pre_ping=True, pool_size=1, max_overflow=0, pool_timeout=0.5,
        connect_args=connect_args,
    )


async def _driver_connection(conn):
    return (await conn.get_raw_connection()).dbapi_connection.driver_connection


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('join_use_nulls', [None, 0])
async def test_native_pool_connects_lazily_and_pings_only_reuse(
    native_pool, join_use_nulls,
):
    settings = {'async_insert': 1, 'wait_for_async_insert': 1}
    if join_use_nulls is not None:
        settings['join_use_nulls'] = join_use_nulls
    original_settings = settings.copy()
    engine = _native_engine(settings=settings, disable_reconnect=True)
    try:
        assert native_pool.wires == []
        async with engine.connect() as conn:
            driver = await _driver_connection(conn)
            assert isinstance(driver, asynch.connection.Connection)
            assert driver.opened and driver.connected
            assert driver.database == 'test'
            assert driver._connection.disable_reconnect is True
            expected_settings = {'join_use_nulls': 1, **original_settings}
            assert driver.settings == expected_settings
            assert settings == original_settings
            wire, = native_pool.wires
            hello, addendum = wire.writes
            assert hello[0] == ClientPacket.HELLO
            assert addendum == b'\x00'

        async with engine.connect() as conn:
            assert await _driver_connection(conn) is driver
        assert native_pool.wires == [wire]
        assert wire.writes == [hello, addendum, bytes([ClientPacket.PING])]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    'failure, error_type, cause_type',
    [
        ('eof', asynch.errors.NetworkError, asynch.errors.OperationalError),
        ('timeout', asynch.errors.SocketTimeoutError, asyncio.TimeoutError),
        ('protocol', asynch.errors.NetworkError,
         asynch.errors.UnexpectedPacketFromServerError),
    ],
)
async def test_native_pool_replaces_failed_ping(
    native_pool, failure, error_type, cause_type,
):
    engine = _native_engine(sync_request_timeout=0.05, disable_reconnect=True)
    errors = []

    @event.listens_for(engine.sync_engine, 'handle_error')
    def remember_error(context):
        assert getattr(context, 'is_pre_ping', context.engine is None)
        assert context.is_disconnect
        errors.append(context.original_exception)

    try:
        async with engine.connect() as conn:
            driver = await _driver_connection(conn)
        wire, = native_pool.wires
        if failure == 'eof':
            wire.ping_eof = True
        elif failure == 'timeout':
            wire.pong = None
        else:
            wire.pong = bytes([ServerPacket.END_OF_STREAM])

        async with engine.connect() as conn:
            replacement = await _driver_connection(conn)
            assert replacement is not driver and replacement.connected
        error, = errors
        assert type(error) is error_type
        assert isinstance(error.__cause__, cause_type)
        assert wire.aborts == 1
        assert wire.writes[-1] == bytes([ClientPacket.PING])
        assert len(native_pool.wires) == 2
        assert len(native_pool.wires[1].writes) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('phase', ['hello', 'ping'])
async def test_native_pool_cancel_checkout_recovers(native_pool, phase):
    engine = _native_engine(connect_timeout=3, sync_request_timeout=3)

    async def checkout():
        async with engine.connect():
            pytest.fail('checkout returned before the peer responded')

    try:
        if phase == 'hello':
            native_pool.configure(lambda wire: setattr(wire, 'hello', None))
        else:
            async with engine.connect():
                pass
            native_pool.wires[0].pong = None

        task = asyncio.create_task(checkout())
        try:
            await asyncio.wait_for(native_pool.attached.wait(), 1)
            wire, = native_pool.wires
            waiting = (
                wire.waiting_for_hello if phase == 'hello'
                else wire.waiting_for_pong
            )
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert wire.aborts == 1
        async with engine.connect() as conn:
            assert (await _driver_connection(conn)).connected
        assert len(native_pool.wires) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('failure', ['timeout', 'protocol'])
async def test_native_pool_failed_hello_preserves_error(native_pool, failure):
    engine = _native_engine(connect_timeout=0.05)
    if failure == 'timeout':
        native_pool.configure(lambda wire: setattr(wire, 'hello', None))
        expected = asynch.errors.SocketTimeoutError
    else:
        native_pool.configure(
            lambda wire: setattr(wire, 'hello', bytes([ServerPacket.PONG]))
        )
        expected = asynch.errors.UnexpectedPacketFromServerError
    try:
        with pytest.raises(exc.DBAPIError) as caught:
            async with engine.connect():
                pytest.fail('checkout returned before a valid Hello')
        assert type(caught.value.orig) is expected
        assert caught.value.__cause__ is caught.value.orig
        if failure == 'timeout':
            assert isinstance(
                caught.value.orig.__cause__, asyncio.TimeoutError
            )
        wire, = native_pool.wires
        assert wire.aborts == 1
        async with engine.connect() as conn:
            assert (await _driver_connection(conn)).connected
        assert len(native_pool.wires) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('failure', ['busy', 'foreign-loop'])
async def test_native_pool_ping_does_not_abort_live_transport(
    native_pool, failure,
):
    engine = _native_engine()
    errors = []

    @event.listens_for(engine.sync_engine, 'handle_error')
    def remember_ping_error(context):
        if getattr(context, 'is_pre_ping', context.engine is None):
            errors.append((context.original_exception, context.is_disconnect))

    try:
        async with engine.connect() as conn:
            adapter = (await conn.get_raw_connection()).dbapi_connection
            driver = adapter.driver_connection
        wire, = native_pool.wires

        async def checkout():
            async with engine.connect():
                pytest.fail('pool returned an unavailable connection')

        try:
            if failure == 'busy':
                driver._connection.is_query_executing = True
                with pytest.raises(exc.DBAPIError) as caught:
                    await checkout()
                expected = asynch.errors.PartiallyConsumedQueryError
            else:
                # The offline syscall guard also blocks asyncio's cross-thread
                # socket wakeup, so wait on a thread future directly.
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(lambda: asyncio.run(checkout()))
                    with pytest.raises(exc.DBAPIError) as caught:
                        future.result(timeout=1)
                expected = asynch.errors.InterfaceError
            assert type(caught.value.orig) is expected
            assert not caught.value.connection_invalidated
            assert errors == [(caught.value.orig, False)]
            assert driver.connected and not wire.closing
            assert len(native_pool.wires) == 1
            assert len(wire.writes) == 2
            async with engine.connect() as conn:
                replacement = await _driver_connection(conn)
                assert replacement is not driver and replacement.connected
            assert len(native_pool.wires) == 2
            assert not wire.closing
            if failure == 'busy':
                # An ordinary adapter ping error must not arm the exemption.
                with pytest.raises(expected):
                    await greenlet_spawn(adapter.ping, False)
            engine.sync_engine.dialect.do_terminate(adapter)
            assert wire.aborts == 1
        finally:
            driver.terminate()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize('failure', ['server', 'network'])
async def test_native_pool_does_not_replay_sent_statement(
    native_pool, failure,
):
    engine = _native_engine()
    statement = 'SELECT business_statement'
    try:
        async with engine.connect() as conn:
            driver = await _driver_connection(conn)
            wire, = native_pool.wires
            if failure == 'server':
                wire.query_response = (
                    bytes([ServerPacket.EXCEPTION]) + struct.pack('<i', 62)
                    + _wire_string(b'DB::Exception')
                    + _wire_string(b'query rejected') + b'\x00\x00'
                )
                error = asynch.errors.ServerException
            else:
                wire.query_error = ConnectionResetError('peer reset')
                error = asynch.errors.NetworkError

            with pytest.raises(exc.DBAPIError) as caught:
                await conn.execute(text(statement))
            assert isinstance(caught.value.orig, error)
            assert caught.value.__cause__ is caught.value.orig
            assert conn.invalidated is (failure == 'network')
            assert driver.connected is (failure == 'server')
            # The driver's own pre-execute probe still precedes business SQL.
            assert wire.writes[2] == bytes([ClientPacket.PING])

        async with engine.connect() as conn:
            reused = await _driver_connection(conn)
            assert (reused is driver) is (failure == 'server')
        sent = [
            chunk for peer in native_pool.wires for chunk in peer.writes
            if statement.encode() in chunk
        ]
        assert len(sent) == 1 and sent[0][0] == ClientPacket.QUERY
    finally:
        await engine.dispose()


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

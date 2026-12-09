import asyncio

import asynch
import pytest
from asynch.cursors import Cursor
from asynch.proto.connection import Connection as ProtoConnection
from sqlalchemy import event, exc, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.util.concurrency import greenlet_spawn

from clickhouse_sqlalchemy.drivers.asynch.connector import (
    AsyncAdapt_asynch_cursor,
)
from tests.config import system_asynch_uri
from tests.testcase import AsynchSessionTestCase


class CursorTestCase(AsynchSessionTestCase):
    async def test_execute_without_context(self):
        raw = await self.session.bind.raw_connection()
        cur = await greenlet_spawn(lambda: raw.cursor())

        await greenlet_spawn(
            lambda: cur.execute('SELECT * FROM system.numbers LIMIT 1')
        )
        rv = cur.fetchall()

        self.assertEqual(len(rv), 1)

        raw.close()

    async def test_execute_with_context(self):
        rv = await self.session.execute(
            text('SELECT * FROM system.numbers LIMIT 1')
        )

        self.assertEqual(len(rv.fetchall()), 1)

    async def test_check_iter_cursor(self):
        rv = await self.session.execute(
            text('SELECT number FROM system.numbers LIMIT 5')
        )

        self.assertListEqual(list(rv), [(x,) for x in range(5)])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'options, expected_block_size',
    [
        ({}, 1000),
        ({'max_row_buffer': 2}, 2),
        ({'yield_per': 2}, 2),
        ({'settings': {'max_threads': 2}}, 1000),
        ({'settings': {'max_block_size': 3}, 'max_row_buffer': 2}, 3),
        ({'max_block_size': 4, 'settings': {'max_block_size': 3}}, 4),
    ],
    ids=[
        'default', 'buffer', 'yield-per', 'other-setting', 'setting', 'option',
    ],
)
async def test_execute_with_stream(options, expected_block_size):
    engine = create_async_engine(system_asynch_uri)
    statement = text(
        "SELECT number, getSetting('max_block_size') FROM numbers(10)"
    )
    original_settings = options.get('settings', {}).copy()
    try:
        async with engine.connect() as connection:
            async with connection.stream(
                statement, execution_options=options
            ) as result:
                rows = [tuple(row) async for row in result]

        assert rows == [(i, expected_block_size) for i in range(10)]
        assert options.get('settings', {}) == original_settings
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stream_preserves_connection_block_size():
    engine = create_async_engine(
        system_asynch_uri,
        connect_args={'settings': {'max_block_size': 3}},
    )
    try:
        async with engine.connect() as connection:
            async with connection.stream_scalars(
                text("SELECT getSetting('max_block_size')")
            ) as result:
                assert [size async for size in result] == [3]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stream_fetchmany_reads_incrementally(monkeypatch):
    original_fetchmany = Cursor.fetchmany
    original_fetchall = Cursor.fetchall
    sizes = []

    async def fetchmany(self, size=None):
        if self._stream_results:
            sizes.append(size)
        return await original_fetchmany(self, size)

    async def fetchall(self):
        assert not self._stream_results, 'stream fetched all rows eagerly'
        return await original_fetchall(self)

    monkeypatch.setattr(Cursor, 'fetchmany', fetchmany)
    monkeypatch.setattr(Cursor, 'fetchall', fetchall)
    engine = create_async_engine(system_asynch_uri)
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = raw.driver_connection._connection
            async with connection.stream(
                text('SELECT number FROM numbers(7)'),
                execution_options={'max_block_size': 2},
            ) as result:
                assert sizes == [1]
                assert driver.is_query_executing
                for expected in ([0, 1], [2, 3], [4, 5], [6], [], []):
                    batch = await result.fetchmany(2)
                    assert [row.number for row in batch] == expected
                assert sizes == [1, 1, 2, 2, 2]
                assert not driver.is_query_executing
            assert await connection.scalar(text('SELECT 42')) == 42
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('count', [0, 7])
async def test_stream_fetchall_reads_remaining_rows(count):
    engine = create_async_engine(system_asynch_uri)
    try:
        async with engine.connect() as connection:
            async with connection.stream_scalars(
                text('SELECT number FROM numbers(:count)').bindparams(
                    count=count
                ),
                execution_options={'max_block_size': 2},
            ) as result:
                assert await result.fetchmany(2) == list(range(min(2, count)))
                assert await result.all() == list(range(2, count))
                assert await result.fetchmany(2) == []
            assert await connection.scalar(text('SELECT 42')) == 42
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit_close', [False, True])
async def test_stream_early_close_releases_owned_connection(
    monkeypatch, explicit_close,
):
    cancelled = []
    original_send_cancel = ProtoConnection.send_cancel

    async def send_cancel(self):
        cancelled.append(self)
        await original_send_cancel(self)

    monkeypatch.setattr(ProtoConnection, 'send_cancel', send_cancel)
    engine = create_async_engine(system_asynch_uri)
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            protocol = raw.driver_connection._connection._connection
            async with connection.stream(
                text('SELECT number FROM numbers(10000)'),
                execution_options={'max_block_size': 2},
            ) as result:
                reader = protocol.reader
                assert (await result.fetchone()).number == 0
                with pytest.raises(exc.ProgrammingError):
                    await connection.scalar(text('SELECT 42'))
                with pytest.raises(exc.ProgrammingError):
                    await connection.stream(text('SELECT 42'))
                assert (await result.fetchone()).number == 1
                assert protocol.is_query_executing
                if explicit_close:
                    await result.close()

            assert result.closed
            assert cancelled == [protocol]
            assert not protocol.is_query_executing
            assert await connection.scalar(text('SELECT 42')) == 42
            assert protocol.reader is reader
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('body_error', [False, True])
async def test_pool_checkin_releases_unclosed_stream(body_error):
    engine = create_async_engine(
        system_asynch_uri, pool_size=1, max_overflow=0,
    )
    query = text('SELECT number FROM numbers(10000)')
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = raw.driver_connection._connection
            if body_error:
                with pytest.raises(ValueError, match='consumer failed'):
                    async with connection.stream(query) as old_result:
                        raise ValueError('consumer failed')
            else:
                old_result = await connection.stream(query)
                assert driver.is_query_executing

        async with engine.connect() as connection:
            assert not driver.is_query_executing
            raw = await connection.get_raw_connection()
            assert raw.driver_connection._connection is driver
            async with connection.stream(query) as result:
                await old_result.close()
                assert (await result.fetchone()).number == 0
                assert driver.is_query_executing
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_read', [False, True])
async def test_stream_read_failure_releases_connection(
    monkeypatch, cancel_read,
):
    original_fetchmany = Cursor.fetchmany
    reading = asyncio.Event()
    sizes = []

    async def fetchmany(self, size=None):
        if self._stream_results:
            sizes.append(size)
            if len(sizes) > 1:
                reading.set()
                if cancel_read:
                    await asyncio.Future()
                raise asynch.errors.NetworkError('connection lost during read')
        return await original_fetchmany(self, size)

    monkeypatch.setattr(Cursor, 'fetchmany', fetchmany)
    engine = create_async_engine(
        system_asynch_uri, pool_size=1, max_overflow=0,
    )
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = raw.driver_connection._connection
            result = await connection.stream(
                text('SELECT number FROM numbers(10000)')
            )
            assert driver.is_query_executing
            if cancel_read:
                task = asyncio.create_task(result.fetchmany(2))
                await asyncio.wait_for(reading.wait(), timeout=5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(exc.OperationalError) as exc_info:
                    await result.fetchmany(2)
                assert exc_info.value.connection_invalidated

            assert connection.invalidated
            assert not driver.connected
            assert not driver.is_query_executing

        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            assert raw.driver_connection._connection is not driver
            assert await connection.scalar(text('SELECT 42')) == 42
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_network_error_is_wrapped_and_invalidates_pool(monkeypatch):
    engine = create_async_engine(
        system_asynch_uri,
        pool_size=1,
        max_overflow=0,
    )
    invalidated = []
    event.listen(
        engine.sync_engine.pool,
        'invalidate',
        lambda dbapi_connection, connection_record, exception:
        invalidated.append(exception),
    )
    original_execute = AsyncAdapt_asynch_cursor.execute

    def fail_query(self, operation, params=None, context=None):
        if operation == 'SELECT 1':
            raise asynch.errors.NetworkError('connection lost')
        return original_execute(self, operation, params, context)

    monkeypatch.setattr(AsyncAdapt_asynch_cursor, 'execute', fail_query)
    try:
        async with engine.connect() as connection:
            with pytest.raises(exc.OperationalError) as exc_info:
                await connection.execute(text('SELECT 1'))

        assert exc_info.value.connection_invalidated is True
        assert invalidated
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pool_pre_ping_replaces_network_disconnected_connection(
        monkeypatch,
):
    engine = create_async_engine(
        system_asynch_uri,
        pool_size=1,
        max_overflow=0,
        pool_pre_ping=True,
    )
    original_ping = asynch.connection.Connection.ping
    failed_pings = []

    async def fail_checkout_ping(self):
        if self is driver:
            failed_pings.append(self)
            raise asynch.errors.NetworkError('connection lost')
        return await original_ping(self)

    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = raw.dbapi_connection.driver_connection
            assert await connection.scalar(text('SELECT 42')) == 42

        monkeypatch.setattr(
            asynch.connection.Connection, 'ping', fail_checkout_ping
        )
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            replacement = raw.dbapi_connection.driver_connection
            assert replacement is not driver and replacement.connected
            assert await connection.scalar(text('SELECT 42')) == 42

        assert failed_pings == [driver]
        assert not driver.connected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_engine_dispose_closes_asynch_connection():
    engine = create_async_engine(
        system_asynch_uri,
        pool_size=1,
        max_overflow=0,
    )
    try:
        async with engine.connect() as connection:
            raw_connection = await connection.get_raw_connection()
            driver_connection = raw_connection.driver_connection
            await connection.execute(text('SELECT 42'))
            assert driver_connection._connection.connected is True

        await engine.dispose()
        assert driver_connection._connection.connected is False
    finally:
        await engine.dispose()

import asyncio
import socket
from contextlib import suppress
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import exc, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.config import host, password, port, user


def _bound_socket(port=0):
    """Hold a port without listening: clients are refused and nobody else can
    take it."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', port))
    return sock


# What the relay sees when the driver drops a connection.
DISCONNECTS = (ConnectionResetError, BrokenPipeError)


class Node:
    """A TCP relay to the test server, so a test can take one address away."""

    def __init__(self):
        self._socket = _bound_socket()
        self.port = self._socket.getsockname()[1]
        self.received = bytearray()
        self.handshake_failure = None
        self.stop_while_receiving = None
        self.stop_before_answering = None
        self._server = None
        self._writers = []
        self._tasks = []

    async def start(self):
        self._server = await asyncio.start_server(
            self._accept, sock=self._socket
        )

    def stop(self):
        if self._server.is_serving():
            self._server.close()
            self._socket = _bound_socket(self.port)
        for writer in self._writers:
            writer.close()

    async def close(self):
        """Stop and leave no task or connection behind."""
        for task in self._tasks:
            task.cancel()
        results = await asyncio.gather(*self._tasks, return_exceptions=True)
        self.stop()
        for writer in self._writers:
            with suppress(*DISCONNECTS):
                await writer.wait_closed()
        await self._server.wait_closed()
        self._socket.close()
        for result in results:
            if isinstance(result, Exception):
                raise result

    def _accept(self, reader, client):
        self._writers.append(client)
        self._tasks.append(asyncio.create_task(self._serve(reader, client)))

    async def _serve(self, reader, client):
        if self.handshake_failure == 'stall':
            with suppress(*DISCONNECTS):
                await reader.read()
        elif self.handshake_failure == 'cut':
            with suppress(*DISCONNECTS):
                await reader.read(65536)
        else:
            server_reader, server = await asyncio.open_connection(host, port)
            self._writers.append(server)
            await asyncio.gather(
                self._relay_requests(reader, server),
                self._relay_answers(server_reader, client),
            )
        client.close()

    def _has_received(self, data):
        return data is not None and data in self.received

    async def _relay_requests(self, reader, server):
        with suppress(*DISCONNECTS):
            while data := await reader.read(65536):
                self.received += data
                if self._has_received(self.stop_while_receiving):
                    self.stop()
                    break
                server.write(data)
        server.close()

    async def _relay_answers(self, reader, client):
        with suppress(*DISCONNECTS):
            while data := await reader.read(65536):
                if self._has_received(self.stop_before_answering):
                    self.stop()
                    return
                client.write(data)
        client.close()


@pytest_asyncio.fixture
async def nodes():
    nodes = {'first': Node(), 'second': Node()}
    for node in nodes.values():
        await node.start()
    yield nodes
    await asyncio.gather(*(node.close() for node in nodes.values()))


def _create_engine(nodes, **options):
    url = URL.create(
        'clickhouse+asynch', username=user, password=password,
        host='127.0.0.1', port=nodes['first'].port, database='system',
        query={
            'alt_hosts': f'127.0.0.1:{nodes["second"].port}',
            'connect_timeout': '1',
        },
    )
    return create_async_engine(
        url, connect_args={'disable_reconnect': True}, pool_pre_ping=True,
        **options
    )


@pytest_asyncio.fixture
async def engine(nodes):
    engine = _create_engine(nodes)
    yield engine
    await engine.dispose()


async def _run_statement(conn, nodes):
    """Run a statement and return the names of the nodes that received it."""
    marker = uuid4().hex
    assert await conn.scalar(text(f"SELECT '{marker}'")) == marker
    return [
        name for name, node in nodes.items()
        if marker.encode() in node.received
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['refuse', 'stall', 'cut'])
async def test_connect_uses_next_node(engine, nodes, failure):
    if failure == 'refuse':
        nodes['first'].stop()
    else:
        nodes['first'].handshake_failure = failure

    async with engine.connect() as conn:
        assert await _run_statement(conn, nodes) == ['second']


@pytest.mark.asyncio
async def test_pool_replaces_connection_to_lost_node(engine, nodes):
    async with engine.connect() as conn:
        assert await _run_statement(conn, nodes) == ['first']

    nodes['first'].stop()
    async with engine.connect() as conn:
        assert await _run_statement(conn, nodes) == ['second']

    await nodes['first'].start()
    async with engine.connect() as pooled, engine.connect() as opened:
        assert await _run_statement(pooled, nodes) == ['second']
        assert await _run_statement(opened, nodes) == ['first']


@pytest.mark.asyncio
@pytest.mark.parametrize('lost', [
    'before-first-statement', 'between-statements', 'during-upload',
    'before-answer',
])
async def test_lost_node_fails_statement_without_replay(engine, nodes, lost):
    marker = uuid4().hex
    statement, rows = f"SELECT '{marker}'", None
    async with engine.connect() as conn:
        if lost == 'between-statements':
            assert await _run_statement(conn, nodes) == ['first']
        if lost == 'during-upload':
            # More than the socket buffers hold, so the driver is still sending
            # when the node goes away.
            statement = "INSERT INTO FUNCTION null('x String') VALUES"
            rows = [{'x': marker * 1000}] * 1000
            nodes['first'].stop_while_receiving = marker.encode()
        elif lost == 'before-answer':
            nodes['first'].stop_before_answering = marker.encode()
        else:
            nodes['first'].stop()

        with pytest.raises(exc.OperationalError):
            await conn.exec_driver_sql(statement, rows)
        assert conn.invalidated
    assert statement.encode() not in nodes['second'].received

    async with engine.connect() as conn:
        assert await _run_statement(conn, nodes) == ['second']


@pytest.mark.asyncio
async def test_null_pool_uses_first_available_node(nodes):
    engine = _create_engine(nodes, poolclass=NullPool)

    async def run_statement():
        async with engine.connect() as conn:
            return await _run_statement(conn, nodes)

    try:
        assert await run_statement() == ['first']
        nodes['first'].stop()
        assert await run_statement() == ['second']
        await nodes['first'].start()
        assert await run_statement() == ['first']
    finally:
        await engine.dispose()

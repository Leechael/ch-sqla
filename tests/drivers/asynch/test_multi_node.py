import asyncio
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import exc, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.config import host, password, port, user


class Node:
    """A TCP relay to the test server, so a test can take one address away."""

    def __init__(self):
        self.port = None
        self.received = bytearray()
        self.handshake_failure = None
        self.stop_before_answering = None
        self._server = None
        self._clients = []

    async def start(self):
        # The first start picks a free port. A restart has to reuse it.
        self._server = await asyncio.start_server(
            self._serve, '127.0.0.1', self.port
        )
        self.port = self._server.sockets[0].getsockname()[1]

    def stop(self):
        self._server.close()
        for client in self._clients:
            client.close()

    async def _serve(self, reader, client):
        self._clients.append(client)
        if self.handshake_failure == 'stall':
            await reader.read()
        elif self.handshake_failure == 'cut':
            await reader.read(65536)
        else:
            server_reader, server = await asyncio.open_connection(host, port)
            await asyncio.gather(
                self._relay_requests(reader, server),
                self._relay_answers(server_reader, client),
            )
        client.close()

    async def _relay_requests(self, reader, server):
        while data := await reader.read(65536):
            self.received += data
            server.write(data)
        server.close()

    async def _relay_answers(self, reader, client):
        while data := await reader.read(65536):
            if (
                self.stop_before_answering is not None
                and self.stop_before_answering in self.received
            ):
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
    for node in nodes.values():
        node.stop()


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
@pytest.mark.parametrize(
    'lost', ['before-first-statement', 'between-statements', 'before-answer'],
)
async def test_lost_node_fails_statement_without_replay(engine, nodes, lost):
    marker = uuid4().hex
    async with engine.connect() as conn:
        if lost == 'between-statements':
            assert await _run_statement(conn, nodes) == ['first']
        if lost == 'before-answer':
            nodes['first'].stop_before_answering = marker.encode()
        else:
            nodes['first'].stop()

        with pytest.raises(exc.OperationalError):
            await conn.execute(text(f"SELECT '{marker}'"))
        assert conn.invalidated
    assert marker.encode() not in nodes['second'].received

    async with engine.connect() as conn:
        assert await _run_statement(conn, nodes) == ['second']


@pytest.mark.asyncio
async def test_null_pool_uses_first_available_node(nodes):
    engine = _create_engine(nodes, poolclass=NullPool)

    async def run_statement():
        async with engine.connect() as conn:
            return await _run_statement(conn, nodes)

    assert await run_statement() == ['first']
    nodes['first'].stop()
    assert await run_statement() == ['second']
    await nodes['first'].start()
    assert await run_statement() == ['first']

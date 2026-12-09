import asyncio
import inspect
from sqlalchemy.engine.interfaces import AdaptedConnection
from sqlalchemy.util.concurrency import await_only

from ..util import strip_pyformat_insert_values_template


def _strip_pyformat_values_template(operation, params, context=None):
    """Truncate the VALUES clause template before ``executemany()``.

    The asynch driver builds value tuples internally when given a list
    of parameter dicts.  If we leave the ``VALUES (%(col)s)`` template
    in the statement, asynch tries to bind the list as a single
    parameter and fails.  Removing the exact values tuple lets asynch
    generate the value rows itself while still receiving the column list
    from the preceding ``INSERT INTO ... (cols) VALUES`` part.
    """
    if not isinstance(params, (list, tuple)):
        return operation, params

    try:
        values_template = context.compiled._clickhouse_insert_values_template
    except AttributeError:
        return operation, params

    if values_template is None:
        return operation, params

    return (
        strip_pyformat_insert_values_template(operation, values_template),
        params,
    )


class AsyncAdapt_asynch_cursor:
    server_side = False
    __slots__ = (
        '_adapt_connection',
        '_connection',
        'await_',
        '_cursor',
        '_rows',
        '_soft_closed_memoized',
    )

    def __init__(self, adapt_connection):
        self._adapt_connection = adapt_connection
        self._connection = adapt_connection._connection  # noqa
        self.await_ = adapt_connection.await_

        cursor = self._connection.cursor()

        self._cursor = self.await_(cursor.__aenter__())
        self._rows = []
        self._soft_closed_memoized = {}

    @property
    def _execute_mutex(self):
        return self._adapt_connection._execute_mutex  # noqa

    @property
    def description(self):
        memoized = getattr(self, '_soft_closed_memoized', {})
        if 'description' in memoized:
            return memoized['description']
        return self._cursor.description or None

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def arraysize(self):
        return self._cursor.arraysize

    @arraysize.setter
    def arraysize(self, value):
        self._cursor.arraysize = value

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    def close(self):
        self._rows[:] = []  # noqa
        if getattr(self, '_soft_closed_memoized', {}):
            return
        try:
            self.await_(self._cursor.close())
        except Exception:
            pass

    async def _close_stream(self):
        connection = self._adapt_connection
        async with self._execute_mutex:
            try:
                if connection._streaming_cursor is self:
                    protocol = self._connection._connection
                    if protocol.is_query_executing:
                        # Cursor.close() does not consume the unread response.
                        # Discard packets through end-of-stream before reuse.
                        await protocol.send_cancel()
                        async for _ in protocol.packet_generator():
                            pass
            except (Exception, asyncio.CancelledError, KeyboardInterrupt) as e:
                self._abort_stream(e)
                raise
            finally:
                if connection._streaming_cursor is self:
                    connection._streaming_cursor = None
                await self._cursor.close()

    async def _async_soft_close(self) -> None:
        """Soft close for SQLAlchemy 2.0.44+ compatibility.

        This method closes the cursor but keeps the results pending.
        See: https://github.com/sqlalchemy/sqlalchemy/commit/2e9902a
        """
        if self.server_side:
            return
        # NOTE: Do NOT clear _rows here! The purpose of "soft close" is to
        # close the cursor while preserving already-fetched results.
        try:
            close = getattr(self._cursor, "close", None)
            if close is None:
                return
            self._soft_closed_memoized = {
                'description': self._cursor.description or None,
            }
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass

    def execute(self, operation, params=None, context=None):
        return self.await_(self._execute_async(operation, params, context))

    async def _execute_async(self, operation, params, context):
        connection = self._adapt_connection
        async with self._execute_mutex:
            connection._ensure_idle()
            if self.server_side:
                self._sqlalchemy_connection = getattr(
                    context, 'root_connection', None
                )
                self._stream_failure = None
                connection._streaming_cursor = self
            try:
                result = await self._cursor.execute(
                    operation, args=params, context=context
                )
            except (Exception, asyncio.CancelledError, KeyboardInterrupt) as e:
                if self.server_side:
                    self._handle_stream_error(e)
                raise

            self._rows = []
            if self.server_side:
                if not self._connection.is_query_executing:
                    connection._streaming_cursor = None
            elif self.description is not None:
                self._rows = list(await self._cursor.fetchall())
            return result

    def executemany(self, operation, params=None, context=None):
        return self.await_(self._executemany_async(operation, params, context))

    async def _executemany_async(self, operation, params, context):
        async with self._execute_mutex:
            self._adapt_connection._ensure_idle()
            operation, params = _strip_pyformat_values_template(
                operation, params, context=context
            )
            return await self._cursor.executemany(
                operation,
                args=params,
                context=context
            )

    def setinputsizes(self, *args):
        pass

    def setoutputsizes(self, *args):
        pass

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row

    def fetchone(self):
        if self.server_side:
            # The driver's streaming fetchone suppresses read exceptions.
            rows = self.fetchmany(1)
            return rows[0] if rows else None
        if self._rows:
            return self._rows.pop(0)
        return None

    def fetchmany(self, size=None):
        if size is None:
            size = self.arraysize
        if self.server_side:
            return self.await_(self._fetch_stream(size))

        retval = self._rows[0:size]
        self._rows[:] = self._rows[size:]
        return retval

    def fetchall(self):
        if self.server_side:
            return self.await_(self._fetch_stream())
        retval = self._rows[:]
        self._rows[:] = []
        return retval

    async def _fetch_stream(self, size=None):
        connection = self._adapt_connection
        async with self._execute_mutex:
            if connection._streaming_cursor is not self:
                return []
            try:
                if size is None:
                    rows = await self._cursor.fetchall()
                else:
                    rows = await self._cursor.fetchmany(size)
            except (Exception, asyncio.CancelledError, KeyboardInterrupt) as e:
                self._handle_stream_error(e)
                raise

            if not self._connection.is_query_executing:
                connection._streaming_cursor = None
            return rows


class AsyncAdapt_asynch_ss_cursor(AsyncAdapt_asynch_cursor):
    server_side = True
    __slots__ = ('_sqlalchemy_connection', '_stream_failure')

    def __init__(self, adapt_connection):
        super().__init__(adapt_connection)
        self._sqlalchemy_connection = None
        self._stream_failure = None

    def _handle_stream_error(self, error):
        connection = self._adapt_connection
        if (
            isinstance(error, connection.dbapi.ServerException)
            and self._connection.connected
            and not self._connection.is_query_executing
        ):
            connection._streaming_cursor = None
        else:
            self._abort_stream(error)

    def _abort_stream(self, error):
        self._stream_failure = error
        self._adapt_connection.terminate()

    def close(self):
        try:
            self.await_(self._close_stream())
        finally:
            error, self._stream_failure = self._stream_failure, None
            owner = self._sqlalchemy_connection
            self._sqlalchemy_connection = None
            # CursorResult.close() logs close errors without invalidating.
            # An old result must not invalidate a replacement checkout.
            if (
                error is not None and owner is not None
                and not (owner.closed or owner.invalidated)
                and owner.connection.dbapi_connection is self._adapt_connection
            ):
                owner.invalidate(error)


class AsyncAdapt_asynch_dbapi:
    def __init__(self, asynch):
        self.asynch = asynch
        self.paramstyle = 'pyformat'
        self._init_dbapi_attributes()

    def _init_dbapi_attributes(self):
        for name in (
                'Error',
                'ServerException',
                'UnexpectedPacketFromServerError',
                'LogicalError',
                'UnknownTypeError',
                'ChecksumDoesntMatchError',
                'TypeMismatchError',
                'UnknownCompressionMethod',
                'TooLargeStringSize',
                'NetworkError',
                'SocketTimeoutError',
                'UnknownPacketFromServerError',
                'CannotParseUuidError',
                'CannotParseDomainError',
                'PartiallyConsumedQueryError',
                'ColumnException',
                'ColumnTypeMismatchException',
                'StructPackException',
                'InterfaceError',
                'DatabaseError',
                'DataError',
                'OperationalError',
                'IntegrityError',
                'InternalError',
                'ProgrammingError',
                'NotSupportedError',
        ):
            setattr(self, name, getattr(self.asynch.errors, name))

    def connect(self, *args, **kwargs) -> 'AsyncAdapt_asynch_connection':
        settings = kwargs.get('settings', {})
        if 'join_use_nulls' not in settings:
            kwargs = {**kwargs, 'settings': {**settings, 'join_use_nulls': 1}}
        connection = self.asynch.connection.Connection(*args, **kwargs)
        # A fresh pool record skips pre-ping, so finish the handshake first.
        await_only(connection.connect())
        return AsyncAdapt_asynch_connection(self, connection)


class AsyncAdapt_asynch_connection(AdaptedConnection):
    await_ = staticmethod(await_only)
    __slots__ = (
        'dbapi', '_execute_mutex', '_streaming_cursor',
        '_skip_pool_termination',
    )

    def __init__(self, dbapi, connection):
        self.dbapi = dbapi
        self._connection = connection
        self._execute_mutex = asyncio.Lock()
        self._streaming_cursor = None
        self._skip_pool_termination = False

    def _ensure_idle(self):
        if self._streaming_cursor is not None:
            raise self.dbapi.ProgrammingError(
                'Close or exhaust the active streaming result before '
                'executing another query on this connection'
            )

    def close_active_stream(self):
        if self._streaming_cursor is not None:
            self.await_(self._streaming_cursor._close_stream())

    def ping(self, reconnect):
        return self.await_(self._ping_async())

    async def _ping_async(self):
        async with self._execute_mutex:
            return await self._connection.ping()

    def terminate_from_pool(self):
        if self._skip_pool_termination:
            self._skip_pool_termination = False
        else:
            self.terminate()

    def character_set_name(self):
        character_set_name = getattr(
            self._connection, 'character_set_name', None
        )
        if character_set_name is None:
            return None

        return character_set_name()

    def autocommit(self, value):
        autocommit = getattr(self._connection, 'autocommit', None)
        if autocommit is None:
            return None

        result = autocommit(value)
        if inspect.isawaitable(result):
            return self.await_(result)
        return result

    def cursor(self, server_side=False):
        if server_side:
            return AsyncAdapt_asynch_ss_cursor(self)
        return AsyncAdapt_asynch_cursor(self)

    def rollback(self):
        self.await_(self._rollback_async())

    async def _rollback_async(self):
        try:
            result = self._connection.rollback()
            if inspect.isawaitable(result):
                return await result
            return result
        except self.dbapi.NotSupportedError:
            return None

    def commit(self):
        self.await_(self._commit_async())

    async def _commit_async(self):
        try:
            result = self._connection.commit()
            if inspect.isawaitable(result):
                return await result
            return result
        except self.dbapi.NotSupportedError:
            return None

    def close(self):
        self._streaming_cursor = None
        result = self._connection.close()
        if inspect.isawaitable(result):
            return self.await_(result)
        return result

    def terminate(self):
        self._streaming_cursor = None
        return self._connection.terminate()

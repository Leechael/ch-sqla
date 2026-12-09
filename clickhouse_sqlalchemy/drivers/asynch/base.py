import asynch

from sqlalchemy import exc
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.pool import AsyncAdaptedQueuePool

from .connector import AsyncAdapt_asynch_dbapi
from ..native.base import (
    ClickHouseDialect_native, ClickHouseExecutionContext,
    ClickHouseNativeSQLCompiler,
)

# Export connector version
VERSION = (0, 0, 1, None)


class ClickHouseAsynchExecutionContext(ClickHouseExecutionContext):
    def create_server_side_cursor(self):
        options = self.execution_options
        # SQLAlchemy's buffered cursor also requires a numeric buffer size.
        max_row_buffer = options.get('max_row_buffer')
        if max_row_buffer is None:
            max_row_buffer = 1000

        # asynch writes the max_block_size option into settings in place,
        # using zero when the option is missing.
        settings = dict(options.get('settings') or {})
        if 'max_block_size' in options:
            max_block_size = options['max_block_size']
        elif 'max_block_size' in settings:
            max_block_size = settings['max_block_size']
        else:
            connection = self._dbapi_connection.driver_connection
            max_block_size = connection._connection.settings.get(
                'max_block_size', max_row_buffer
            )
        self.execution_options = options.union({
            'max_block_size': max_block_size,
            'max_row_buffer': max_row_buffer,
            'settings': settings,
            'stream_results': True,
        })
        return self._dbapi_connection.cursor(server_side=True)


class ClickHouseAsynchSQLCompiler(ClickHouseNativeSQLCompiler):
    pass


class ClickHouseDialect_asynch(ClickHouseDialect_native):
    driver = 'asynch'
    execution_ctx_cls = ClickHouseAsynchExecutionContext
    statement_compiler = ClickHouseAsynchSQLCompiler

    is_async = True
    supports_statement_cache = True
    supports_server_side_cursors = True
    has_terminate = True

    @classmethod
    def import_dbapi(cls):
        return AsyncAdapt_asynch_dbapi(asynch)

    @classmethod
    def get_pool_class(cls, url):
        return AsyncAdaptedQueuePool

    def do_ping(self, dbapi_connection):
        try:
            dbapi_connection.ping(reconnect=False)
        except self.loaded_dbapi.Error as error:
            if isinstance(error, (asynch.errors.InterfaceError,
                                  asynch.errors.PartiallyConsumedQueryError)):
                # SQLAlchemy discards the record on any checkout error. Do not
                # abort a transport in use by a query or another live loop.
                dbapi_connection._skip_pool_termination = True

            if hasattr(self, '_do_ping_w_event'):
                raise

            # Older pools call do_ping directly. Match the error handling
            # their DefaultDialect.do_ping used to do around SELECT 1.
            is_disconnect = self.is_disconnect(error, dbapi_connection, None)
            if self._has_events:
                try:
                    Connection._handle_dbapi_exception_noconnection(
                        error, self, is_disconnect=is_disconnect,
                        invalidate_pool_on_disconnect=False,
                    )
                except exc.StatementError as wrapped:
                    is_disconnect = wrapped.connection_invalidated
            if is_disconnect:
                return False
            raise
        return True

    def do_terminate(self, dbapi_connection):
        dbapi_connection.terminate_from_pool()

    def is_disconnect(self, e, connection, cursor):
        if getattr(cursor, '_stream_failure', None) is not None:
            return True
        seen = set()
        while e is not None and id(e) not in seen:
            seen.add(id(e))
            if isinstance(
                    e,
                    (asynch.errors.NetworkError,
                     asynch.errors.SocketTimeoutError),
            ):
                return True
            e = e.__cause__
        return False

    def _execute(self, connection, sql, scalar=False, **kwargs):
        if isinstance(sql, str):
            # Makes sure the query will go through the
            # `ClickHouseExecutionContext` logic.
            sql = TextClause(sql)
        f = connection.scalar if scalar else connection.execute
        return f(sql, kwargs)

    def do_execute(self, cursor, statement, parameters, context=None):
        statement, parameters = self._prepare_flattened_nested_insert(
            statement, parameters, context, cursor
        )
        cursor.execute(statement, parameters, context)
        self._remember_flatten_nested_setting(statement, cursor)

    def do_rollback(self, dbapi_connection):
        # Rollback is also called when a connection goes back to the pool.
        dbapi_connection.close_active_stream()

    def do_executemany(self, cursor, statement, parameters, context=None):
        # Expand dict-style Nested payloads before the asynch driver sees
        # them.  The VALUES template is stripped separately in the cursor
        # wrapper because asynch builds value rows itself.
        statement, parameters = self._prepare_flattened_nested_insert(
            statement, parameters, context, cursor
        )
        cursor.executemany(statement, parameters, context)


dialect = ClickHouseDialect_asynch

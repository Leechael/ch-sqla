import re
from uuid import uuid4

from .escaper import Escaper
from .transport import RequestsTransport

# PEP 249 module globals
apilevel = '2.0'
# Threads may share the module and connections.
threadsafety = 2
# Python extended format codes, e.g. ...WHERE name=%(name)s
paramstyle = 'pyformat'


_insert_prefix_token_re = re.compile(
    r'\s+|(?:--|#)[^\r\n]*|/\*|INSERT\b', re.IGNORECASE,
)
_block_comment_delimiter_re = re.compile(r'/\*|\*/')


def _starts_with_insert(operation):
    offset = 0
    while (token := _insert_prefix_token_re.match(operation, offset)):
        value = token.group()
        offset = token.end()
        if value.upper() == 'INSERT':
            return True
        if value == '/*':
            depth = 1
            for delimiter in _block_comment_delimiter_re.finditer(
                operation, offset,
            ):
                depth += 1 if delimiter.group() == '/*' else -1
                if depth == 0:
                    offset = delimiter.end()
                    break
            else:
                return False
    return False


class Error(Exception):
    """
    Exception that is the base class of all other error exceptions.
    You can use this to catch all errors with one single except statement.
    """
    pass


class NotSupportedError(Error):
    pass


def connect(*args, **kwargs):
    """
    Make new connection.
    """
    return Connection(*args, **kwargs)


class Connection(object):
    transport_cls = RequestsTransport

    def __init__(self, *args, **kwargs):

        stream = bool(kwargs.pop('stream', None))
        self._prefetch = not stream

        # TODO: support `stream` argument in the transport.
        self.transport = self.transport_cls(*args, **kwargs)
        super(Connection, self).__init__()

    def close(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass

    def cursor(self):
        return Cursor(self)


class Cursor(object):
    """
    These objects represent a database cursor, which is used to manage
    the context of a fetch operation.

    Cursors are not isolated, i.e., any changes done to the database
    by a cursor are immediately visible by other cursors or connections.
    """
    class States(object):
        (
            NONE,
            RUNNING,
            FINISHED
        ) = range(3)

    _states = States()

    _params_escaper = Escaper()

    _columns = None
    _types = None
    # Result data iterable:
    _response = None
    # Prefetched rows are stored in reverse order so fetchone can pop the tail.
    _rows = None

    def __init__(self, connection):
        self._connection = connection
        self._reset_state()
        self._arraysize = 1
        super(Cursor, self).__init__()

    @property
    def rowcount(self):
        # TODO: initial len(self._rows)?
        return -1

    @property
    def description(self):
        columns = self._columns or []
        types = self._types or []

        return [
            (name, type_code, None, None, None, None, True)
            for name, type_code in zip(columns, types)
        ]

    def close(self):
        pass

    def _prepare(self, raw_sql, context=None):
        if context:
            execution_options = context.execution_options
        else:
            execution_options = {}

        if execution_options.get('external_tables'):
            raise NotImplementedError(
                'External tables are not supported by the HTTP driver; '
                'use the native or asynch driver instead.'
            )

        settings = execution_options.get('settings')
        if settings:
            raw_settings = ", ".join(
                f"{key}={value}" for key, value in settings.items()
            )
            raw_sql = raw_sql + " SETTINGS " + raw_settings

        return raw_sql

    def execute(self, operation, parameters=None, context=None):
        raw_sql = operation

        if parameters is not None:
            raw_sql = raw_sql % self._params_escaper.escape(parameters)

        self._reset_state()
        self._begin_query()

        transport = self._connection.transport
        params = {'query_id': self._query_id}
        raw_sql = self._prepare(raw_sql, context)
        response_gen = transport.execute(raw_sql, params=params)

        self._process_response(response_gen)
        self._end_query()

    def executemany(self, operation, seq_of_parameters, context=None):
        # Compiled INSERTs can have a WITH prefix.
        if (
            not getattr(context, 'isinsert', False)
            and not _starts_with_insert(operation)
        ):
            # Separate mutation requests can leave a partially applied batch.
            raise NotSupportedError(
                'HTTP executemany() supports only INSERT ... VALUES. '
                'Execute UPDATE and DELETE statements individually.'
            )

        index = operation.index('VALUES') + 7
        values_tpl = operation[index:]
        params = ', '.join(
            values_tpl % self._params_escaper.escape(params)
            for params in seq_of_parameters
        )
        self.execute(operation[:index] + params)

    def check_query_started(self):
        if self._state == self._states.NONE:
            raise RuntimeError("No query yet")

    def fetchone(self):
        self.check_query_started()

        # `self._prefetch` case:
        if self._rows is not None:
            if not self._rows:
                return None
            return self._rows.pop()

        return next(self._response, None)

    def fetchmany(self, size=1):
        self.check_query_started()

        # `self._prefetch` case:
        if self._rows is not None:
            if size is None:
                # The previous list slices returned all rows without draining.
                return self._rows[::-1]
            stop = slice(size).indices(len(self._rows))[1]
            start = len(self._rows) - stop
            rv = self._rows[start:]
            del self._rows[start:]
            rv.reverse()
            return rv

        rows = []
        for _ in range(size):
            row = self.fetchone()
            if row is None:
                break
            rows.append(row)
        return rows

    def fetchall(self):
        self.check_query_started()

        # `self._prefetch` case:
        if self._rows is not None:
            rv = self._rows
            self._rows = []
            rv.reverse()
            return rv

        rows = []
        while True:
            row = self.fetchone()
            if row is None:
                break
            rows.append(row)
        return rows

    @property
    def arraysize(self):
        return self._arraysize

    @arraysize.setter
    def arraysize(self, value):
        self._arraysize = value

    def setinputsizes(self, sizes):
        pass

    def setoutputsize(self, size, column=None):
        pass

    # Private and non-standard methods.
    def cancel(self):
        """
        Cancels query. Not in PEP 249 standard.
        """
        if self._state == self._states.NONE or self._query_id is None:
            raise RuntimeError("No query yet")

        # Try to cancel query by sending query with the same query_id.
        transport = self._connection.transport
        params = {'query_id': self._query_id}
        transport.execute('SELECT 1', params=params)

        self._end_query()
        self._query_id = None
        self._rows = None

    @property
    def _prefetch(self):
        return self._connection._prefetch

    def _process_response(self, response):
        response = iter(response)

        self._columns = next(response, None)
        self._types = next(response, None)
        self._response = response

        if self._prefetch:
            self._rows = list(response)
            self._rows.reverse()

    def _reset_state(self):
        """
        Resets query state and get ready for another query.
        """
        self._query_id = None
        self._state = self._states.NONE

        self._columns = None
        self._types = None
        self._rows = None
        self._response = None

    def _begin_query(self):
        self._state = self._states.RUNNING
        self._query_id = uuid4()

    def _end_query(self):
        self._state = self._states.FINISHED

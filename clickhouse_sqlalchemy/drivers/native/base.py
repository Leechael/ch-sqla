from urllib.parse import quote

from sqlalchemy.sql.elements import TextClause
from sqlalchemy.util import asbool

from . import connector
from ..base import (
    ClickHouseDialect, ClickHouseExecutionContextBase, ClickHouseSQLCompiler,
)
from ..util import (
    get_pyformat_insert_values_template,
    strip_pyformat_insert_values_template,
    _pyformat_placeholder_re,
)
from sqlalchemy.engine.interfaces import ExecuteStyle
from sqlalchemy import __version__ as sqlalchemy_version

# Export connector version
VERSION = (0, 0, 2, None)

sqlalchemy_version = tuple(
    (int(x) if x.isdigit() else x) for x in sqlalchemy_version.split('.')
)


class ClickHouseExecutionContext(ClickHouseExecutionContextBase):
    def pre_exec(self):
        if not self.isinsert or self.compiled.statement.select is not None:
            return

        if getattr(self.compiled, '_clickhouse_inline_insert_values', False):
            # Native protocol batches send data separately from the VALUES
            # clause. Keep inline expressions on the single execute path.
            if self.executemany:
                raise NotImplementedError(
                    'Batch INSERT with inline SQL expressions is not '
                    'supported by native/asynch drivers. Execute each row '
                    'separately or pass plain values for all columns.'
                )
        elif self.parameters != [{}] and getattr(
            self.compiled, '_clickhouse_insert_values_template', None
        ):
            self.execute_style = ExecuteStyle.EXECUTEMANY


class ClickHouseNativeSQLCompiler(ClickHouseSQLCompiler):

    def visit_insert(self, insert_stmt, asfrom=False, **kw):
        rv = super(ClickHouseNativeSQLCompiler, self).visit_insert(
            insert_stmt, asfrom=asfrom, **kw)

        if kw.get('literal_binds'):
            return rv

        if insert_stmt._multi_values:
            return rv

        if insert_stmt._values:
            values_template = get_pyformat_insert_values_template(rv)
            if (
                values_template is None
                or _pyformat_placeholder_re.sub(
                    '', values_template
                ).strip('(), \t\r\n')
            ):
                # Stripping this template would lose the inline expressions.
                self._clickhouse_inline_insert_values = True
            else:
                # Pure-pyformat template.
                # Store so asynch can strip and rebuild from params.
                self._clickhouse_insert_values_template = values_template
            return rv

        values_template = get_pyformat_insert_values_template(rv)
        self._clickhouse_insert_values_template = values_template

        # Remove pyformat templates from VALUES clause if exists.
        # ClickHouse server since version 19.3.3 parse query after VALUES and
        # allows inplace parameters.
        # Example: INSERT INTO test (x) VALUES (1), (2).
        return strip_pyformat_insert_values_template(rv, values_template)


class ClickHouseDialect_native(ClickHouseDialect):
    driver = 'native'
    execution_ctx_cls = ClickHouseExecutionContext
    statement_compiler = ClickHouseNativeSQLCompiler

    supports_statement_cache = True

    @classmethod
    def import_dbapi(cls):
        return connector

    def create_connect_args(self, url):
        use_quote = sqlalchemy_version < (2, 0, 24)

        url = url.set(drivername='clickhouse')
        if url.username:
            username = quote(url.username) if use_quote else url.username
            url = url.set(username=username)

        if url.password:
            password = quote(url.password) if use_quote else url.password
            url = url.set(password=password)

        query = dict(url.query)
        self.engine_reflection = asbool(
            query.pop('engine_reflection', 'true')
        )
        url = url.set(query=query)

        return (url.render_as_string(hide_password=False), ), {}

    def _execute(self, connection, sql, scalar=False, **kwargs):
        if isinstance(sql, str):
            # Makes sure the query will go through the
            # `ClickHouseExecutionContext` logic.
            sql = TextClause(sql)
        f = connection.scalar if scalar else connection.execute
        return f(sql, kwargs)


dialect = ClickHouseDialect_native

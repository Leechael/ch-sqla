import re

from datetime import datetime
from decimal import Decimal
from functools import partial

from ipaddress import IPv4Address, IPv6Address

import requests

from ...exceptions import DatabaseException
from .exceptions import HTTPException
from .utils import array_field_reader, parse_tsv, parse_tsv_field


DEFAULT_DDL_TIMEOUT = None
TYPED_RESULT_FORMAT = 'TabSeparatedWithNamesAndTypes'
DATE_NULL = '0000-00-00'
DATETIME_NULL = '0000-00-00 00:00:00'

EXTRACT_SUBTYPE_RE = re.compile(r'^[^\(]+\((.+)\)$')


def bool_converter(x):
    if x in ('true', '1'):
        return True
    if x in ('false', '0'):
        return False
    raise ValueError(f'Invalid ClickHouse Bool value: {x!r}')


def date_converter(x):
    if x != DATE_NULL:
        return datetime.strptime(x, '%Y-%m-%d').date()
    return None


def datetime_converter(x):
    if x == DATETIME_NULL:
        return None
    elif len(x) > 19:
        return datetime.strptime(x, '%Y-%m-%d %H:%M:%S.%f')
    else:
        return datetime.strptime(x, '%Y-%m-%d %H:%M:%S')


def datetime64_converter(x):
    """Keep the first six fractional digits without rounding the wall time."""
    seconds, separator, fraction = x.partition('.')
    if 6 < len(fraction) <= 9 and fraction.isascii() and fraction.isdecimal():
        x = seconds + separator + fraction[:6]
    return datetime_converter(x)


def nullable_converter(subtype_str, x):
    if x is None:
        return None

    converter = _get_type(subtype_str)
    return converter(x) if converter else x


def nothing_converter(x):
    return None


converters = {
    'Bool': bool_converter,
    'Int8': int,
    'UInt8': int,
    'Int16': int,
    'UInt16': int,
    'Int32': int,
    'UInt32': int,
    'Int64': int,
    'UInt64': int,
    'Int128': int,
    'UInt128': int,
    'Int256': int,
    'UInt256': int,
    'Float32': float,
    'Float64': float,
    'Decimal': Decimal,
    'Date': date_converter,
    'DateTime': datetime_converter,
    'DateTime64': datetime64_converter,
    'IPv4': IPv4Address,
    'IPv6': IPv6Address,
    'Nullable': nullable_converter,
    'Nothing': nothing_converter,
}


def _get_type(type_str):
    result = converters.get(type_str)
    if result is not None:
        return result
    if type_str.startswith('DateTime(') and type_str.endswith(')'):
        # ClickHouse already rendered the wall time in the named timezone.
        return converters['DateTime']
    # sometimes type_str is DateTime64(x)
    if type_str.startswith('DateTime64'):
        return converters['DateTime64']
    if type_str.startswith('Decimal'):
        return converters['Decimal']
    if type_str.startswith('Nullable('):
        subtype_str = EXTRACT_SUBTYPE_RE.match(type_str).group(1)
        return partial(converters['Nullable'], subtype_str)
    return None


def _convert_tsv_field(converter, errors, field):
    value = parse_tsv_field(field, errors)
    return converter(value) if converter else value


class RequestsTransport(object):

    def __init__(
            self,
            db_url, db_name, username, password,
            timeout=None, ch_settings=None, *,
            session_id=None, **kwargs):

        self.db_url = db_url
        self.db_name = db_name
        self.session_id = session_id
        self.auth = None
        if username is not None or password is not None:
            self.auth = (
                '' if username is None else username,
                '' if password is None else password,
            )
        self.timeout = float(timeout) if timeout is not None else None
        self.verify = kwargs.pop('verify', True)
        self.cert = kwargs.pop('cert', None)
        self.headers = {
            key[8:]: value
            for key, value in kwargs.items()
            if key.startswith('header__')
        }

        self.unicode_errors = kwargs.pop('unicode_errors', 'replace')

        ch_settings = dict(ch_settings or {})
        self.ch_settings = ch_settings

        self.ch_settings['default_format'] = TYPED_RESULT_FORMAT

        ddl_timeout = kwargs.pop('ddl_timeout', DEFAULT_DDL_TIMEOUT)
        if ddl_timeout is not None:
            self.ch_settings['distributed_ddl_task_timeout'] = int(ddl_timeout)

        # By default, keep connection open between queries.
        http = kwargs.pop('http_session', requests.Session)
        self.http = http() if callable(http) else http

        super(RequestsTransport, self).__init__()

    def execute(self, query, params=None):
        """
        Parse a typed response, or return nothing for an empty response.

        Without X-ClickHouse-Format (e.g. behind a proxy), assume the
        requested default. The body alone cannot distinguish typed TSV
        headers from arbitrary data rows, so custom formats require raw().
        """
        r = self._send(query, params=params, stream=True)
        headers = getattr(r, 'headers', None) or {}
        result_format = headers.get('X-ClickHouse-Format')
        if result_format is not None and result_format.lower() not in (
            TYPED_RESULT_FORMAT.lower(), 'tsvwithnamesandtypes',
        ):
            raise self._result_error(
                r,
                'Unsupported ClickHouse HTTP result format '
                f'{result_format!r}; expected {TYPED_RESULT_FORMAT}. '
                'Use raw() for other formats.',
            )

        lines = r.iter_lines()
        first_line = next(lines, None)
        if first_line is None:
            # Empty result; e.g. a DDL request.
            return

        names = parse_tsv(first_line, self.unicode_errors)
        types = parse_tsv(next(lines, b''), self.unicode_errors)
        if len(names) != len(types) or not all(types):
            raise self._result_error(
                r, 'Invalid ClickHouse HTTP result metadata; '
                f'expected names and types in {TYPED_RESULT_FORMAT}.',
            )

        array_readers = [
            array_field_reader(type_, self.unicode_errors) for type_ in types
        ]
        readers = [
            reader or partial(
                _convert_tsv_field, _get_type(type_), self.unicode_errors,
            )
            for reader, type_ in zip(array_readers, types)
        ]
        has_array_reader = any(array_readers)

        yield names
        yield types

        for line in lines:
            # Arrays have their own quoted-string escapes. Unescaping the
            # whole field here would erase delimiters before parsing them.
            fields = line.split(b'\t')
            if has_array_reader and len(fields) != len(readers):
                raise self._result_error(
                    r, 'Invalid ClickHouse HTTP row; expected '
                    f'{len(readers)} fields, got {len(fields)}.',
                )
            yield [read(field) for read, field in zip(readers, fields)]

    @staticmethod
    def _result_error(response, message):
        # Do not leave an unread streamed response holding a connection.
        close = getattr(response, 'close', None)
        if close is not None:
            close()
        return DatabaseException(HTTPException(message))

    def raw(self, query, params=None, stream=False):
        """
        Performs raw query to database. Returns its output
        :param query: Query to execute
        :param params: Additional params should be passed during query.
        :param stream: If flag is true, Http response from ClickHouse will be
            streamed.
        :return: Query execution result
        """
        return self._send(query, params=params, stream=stream).text

    def _send(self, data, params=None, stream=False):
        data = data.encode('utf-8')
        params = dict(params or {})
        if self.session_id is not None:
            params.setdefault('session_id', self.session_id)
        params['database'] = self.db_name
        params.update(self.ch_settings)

        # TODO: retries, prepared requests
        r = self.http.post(
            self.db_url, auth=self.auth, params=params, data=data,
            stream=stream, timeout=self.timeout, headers=self.headers,
            verify=self.verify, cert=self.cert
        )
        if r.status_code != 200:
            orig = HTTPException(r.text)
            orig.code = r.status_code
            raise DatabaseException(orig)
        return r

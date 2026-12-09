import codecs
import re

from functools import partial
from math import isfinite
from struct import Struct


_INT_TYPE = re.compile(r'(U?)Int(8|16|32|64|128|256)')
_INT_TOKEN = re.compile(rb'-?[0-9]{1,78}')  # At most UInt256's width.
_FLOAT_TOKEN = re.compile(
    rb'-?(?:[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?|inf|nan)',
)
_FLOAT32 = Struct('!f')
_STRING_SPECIAL = re.compile(rb"['\\\x00\x08\t\n\f\r]")
# ClickHouse escapes consume exactly one byte after the backslash.
_STRING_ESCAPES = {
    ord('0'): 0,
    ord('b'): ord('\b'),
    ord('t'): ord('\t'),
    ord('n'): ord('\n'),
    ord('f'): ord('\f'),
    ord('r'): ord('\r'),
    ord("'"): ord("'"),
    ord('\\'): ord('\\'),
}


def unescape(value, errors=None):
    if errors is None:
        errors = 'replace'
    return codecs.escape_decode(value)[0].decode('utf-8', errors=errors)


def parse_tsv_field(value, errors=None):
    return None if value == b'\\N' else unescape(value, errors)


def parse_tsv(line, errors=None):
    return [parse_tsv_field(x, errors) for x in line.split(b'\t')]


class _ArrayField:
    """Read ClickHouse quoted values directly from the wire field."""

    def __init__(self, data, errors):
        self.data = data
        self.errors = 'replace' if errors is None else errors
        self.pos = 0

    def invalid(self):
        raise ValueError(f'Invalid ClickHouse Array value at byte {self.pos}')

    def consume(self, token):
        if self.data.startswith(token, self.pos):
            self.pos += len(token)
            return True
        return False

    def expect(self, token):
        if not self.consume(token):
            self.invalid()

    def array(self, read_item):
        self.expect(b'[')
        result = []
        if not self.consume(b']'):
            while True:
                result.append(read_item(self))
                if self.consume(b']'):
                    break
                self.expect(b',')
        return result

    def nullable(self, read_item):
        return None if self.consume(b'NULL') else read_item(self)

    def string(self):
        self.expect(b"'")
        start = self.pos
        decoded = None
        while True:
            match = _STRING_SPECIAL.search(self.data, self.pos)
            if match is None:
                self.invalid()
            self.pos = match.end()
            if match[0] == b"'":
                tail = self.data[start:match.start()]
                if decoded is None:
                    return tail.decode('utf-8', self.errors)
                decoded.extend(tail)
                return decoded.decode('utf-8', self.errors)
            if (match[0] != b'\\' or self.pos == len(self.data)
                    or self.data[self.pos] not in _STRING_ESCAPES):
                self.invalid()
            if decoded is None:
                decoded = bytearray()
            decoded.extend(self.data[start:match.start()])
            decoded.append(_STRING_ESCAPES[self.data[self.pos]])
            self.pos += 1
            start = self.pos

    def boolean(self):
        if self.consume(b'true') or self.consume(b'1'):
            return True
        if self.consume(b'false') or self.consume(b'0'):
            return False
        self.invalid()

    def number(self, pattern):
        match = pattern.match(self.data, self.pos)
        if match is None:
            self.invalid()
        self.pos = match.end()
        return match[0]

    def integer(self, minimum, maximum):
        value = int(self.number(_INT_TOKEN))
        if not minimum <= value <= maximum:
            self.invalid()
        return value

    def floating_point(self, single_precision):
        token = self.number(_FLOAT_TOKEN)
        value = float(token)
        if not isfinite(value):
            if token in (b'inf', b'-inf', b'nan', b'-nan'):
                return value
            self.invalid()
        if single_precision:
            # The server sends the shortest decimal for a 32-bit float.
            # Round to that width before returning it as a Python float.
            try:
                value = _FLOAT32.unpack(_FLOAT32.pack(value))[0]
            except OverflowError:
                self.invalid()
        if value == 0 and token.lstrip(b'-').split(b'e', 1)[0].strip(b'0.'):
            self.invalid()
        return value


def _array_item_reader(type_str):
    if type_str.startswith('Array(') and type_str.endswith(')'):
        read_item = _array_item_reader(type_str[6:-1])
        if read_item is not None:
            return partial(_ArrayField.array, read_item=read_item)
    elif type_str.startswith('Nullable(') and type_str.endswith(')'):
        read_item = _array_item_reader(type_str[9:-1])
        if read_item is not None:
            return partial(_ArrayField.nullable, read_item=read_item)
    elif type_str == 'String':
        return _ArrayField.string
    elif type_str == 'Bool':
        return _ArrayField.boolean
    elif type_str == 'Nothing':
        # Nothing is only representable as an empty array or NULL.
        return _ArrayField.invalid
    elif type_str in ('Float32', 'Float64'):
        return partial(
            _ArrayField.floating_point, single_precision=type_str == 'Float32',
        )
    elif match := _INT_TYPE.fullmatch(type_str):
        signed = not match[1]
        limit = 1 << (int(match[2]) - signed)
        return partial(
            _ArrayField.integer, minimum=-limit if signed else 0,
            maximum=limit - 1,
        )
    return None


def _parse_array(read_array, errors, data):
    field = _ArrayField(data, errors)
    result = read_array(field)
    if field.pos != len(data):
        field.invalid()
    return result


def array_field_reader(type_str, errors):
    if type_str.startswith('Array('):
        read_array = _array_item_reader(type_str)
        if read_array is not None:
            return partial(_parse_array, read_array, errors)
    return None

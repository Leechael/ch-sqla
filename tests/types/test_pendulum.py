from datetime import date, datetime, timedelta, timezone
import re

import pytest

from sqlalchemy import Column, MetaData
from sqlalchemy.sql.ddl import CreateTable

from clickhouse_sqlalchemy import engines, Table
from clickhouse_sqlalchemy.drivers.http.base import ClickHouseDialect_http
from clickhouse_sqlalchemy.drivers.http.escaper import Escaper

pendulum = pytest.importorskip("pendulum")

from clickhouse_sqlalchemy.types.pendulum import (  # noqa: E402
    PendulumDate,
    PendulumDateTime,
    PendulumDateTime64,
)

dialect = ClickHouseDialect_http()


def compile_table(type_):
    table = Table(
        'test',
        MetaData(),
        Column('x', type_, primary_key=True),
        engines.Memory()
    )
    sql = str(CreateTable(table).compile(dialect=dialect))
    return re.sub(r'[\n\t]', '', sql).strip()


def test_datetime_processor_naive():
    process = PendulumDateTime().result_processor(dialect, None)
    value = process(datetime(2024, 1, 15, 10, 30, 0))
    assert isinstance(value, pendulum.DateTime)
    assert value.year == 2024
    assert value.month == 1
    assert value.day == 15
    assert value.hour == 10
    assert value.minute == 30
    assert value.second == 0


def test_datetime_processor_tz_aware():
    tz = timezone(timedelta(hours=3))
    process = PendulumDateTime().result_processor(dialect, None)
    value = process(datetime(2024, 1, 15, 10, 30, 0, tzinfo=tz))
    assert isinstance(value, pendulum.DateTime)
    assert value.utcoffset() == timedelta(hours=3)


def test_datetime64_processor():
    process = PendulumDateTime64(6, 'UTC').result_processor(dialect, None)
    value = process(datetime(2024, 1, 15, 10, 30, 0, 123456))
    assert isinstance(value, pendulum.DateTime)
    assert value.microsecond == 123456


def test_date_processor():
    process = PendulumDate().result_processor(dialect, None)
    value = process(date(2024, 1, 15))
    assert isinstance(value, pendulum.Date)
    assert not isinstance(value, pendulum.DateTime)
    assert value == date(2024, 1, 15)


def test_processor_none():
    assert PendulumDateTime().result_processor(dialect, None)(None) is None
    assert PendulumDateTime64().result_processor(dialect, None)(None) is None
    assert PendulumDate().result_processor(dialect, None)(None) is None


def test_datetime_ddl():
    assert compile_table(PendulumDateTime) == \
        'CREATE TABLE test (x DateTime) ENGINE = Memory'
    assert compile_table(PendulumDateTime('Europe/Moscow')) == \
        "CREATE TABLE test (x DateTime('Europe/Moscow')) ENGINE = Memory"


def test_datetime64_ddl():
    assert compile_table(PendulumDateTime64(3)) == \
        'CREATE TABLE test (x DateTime64(3)) ENGINE = Memory'
    assert compile_table(PendulumDateTime64(6, 'UTC')) == \
        "CREATE TABLE test (x DateTime64(6, 'UTC')) ENGINE = Memory"


def test_date_ddl():
    assert compile_table(PendulumDate) == \
        'CREATE TABLE test (x Date) ENGINE = Memory'


def test_escaper_datetime():
    escaper = Escaper()
    value = escaper.escape_item(pendulum.datetime(2024, 1, 15, 10, 30, 0))
    assert value == "'2024-01-15 10:30:00'"


def test_escaper_date():
    escaper = Escaper()
    value = escaper.escape_item(pendulum.date(2024, 1, 15))
    assert value == "'2024-01-15'"

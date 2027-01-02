from sqlalchemy import Column, MetaData, func

from clickhouse_sqlalchemy import (
    Table,
    delete,
    in_external,
    insert,
    select,
    types,
    union,
    union_all,
    update,
)
from clickhouse_sqlalchemy.drivers.http.base import ClickHouseDialect_http
from clickhouse_sqlalchemy.drivers.native.base import ClickHouseDialect_native
from clickhouse_sqlalchemy.sql.dml import Delete, Insert, Update
from clickhouse_sqlalchemy.sql.selectable import CompoundSelect
from tests.testcase import CompilationTestCase


class DMLAndCompoundSettingsTestCase(CompilationTestCase):
    def test_table_and_top_level_factories_return_ch_subclasses(self):
        t = Table('t', MetaData(), Column('x', types.Int32))
        self.assertIsInstance(insert(t), Insert)
        self.assertIsInstance(t.insert(), Insert)
        self.assertIsInstance(update(t), Update)
        self.assertIsInstance(t.update(), Update)
        self.assertIsInstance(delete(t), Delete)
        self.assertIsInstance(t.delete(), Delete)
        self.assertIsInstance(union(select(t.c.x), select(t.c.x)), CompoundSelect)
        self.assertIsInstance(
            union_all(select(t.c.x), select(t.c.x)), CompoundSelect
        )
        self.assertIsInstance(
            select(t.c.x).union(select(t.c.x)), CompoundSelect
        )
        self.assertIsInstance(
            select(t.c.x).union_all(select(t.c.x)), CompoundSelect
        )

    def test_settings_chaining_cache_keys_and_precedence(self):
        t = Table('t', MetaData(), Column('x', types.Int32))
        stmts = [
            insert(t).values(x=1),
            update(t).where(t.c.x == 1).values(x=2),
            delete(t).where(t.c.x == 1),
            union(select(t.c.x), select(t.c.x)),
            union_all(select(t.c.x), select(t.c.x)),
        ]
        for base in stmts:
            s1 = base.settings(max_execution_time=10)
            s2 = s1.settings(max_execution_time=20, async_insert=1)
            self.assertIsNone(base._settings)
            self.assertEqual(s1._settings, {'max_execution_time': 10})
            self.assertEqual(
                s2._settings, {'max_execution_time': 20, 'async_insert': 1}
            )
            k0 = base._generate_cache_key()
            k1 = s1._generate_cache_key()
            k2 = s2._generate_cache_key()
            self.assertIsNotNone(k0)
            self.assertIsNotNone(k1)
            self.assertIsNotNone(k2)
            self.assertEqual(k0.key, k1.key)
            self.assertEqual(k1.key, k2.key)

            for dialect in (ClickHouseDialect_native(), ClickHouseDialect_http()):
                compiled = s2.compile(dialect=dialect)
                merged = (
                    dialect.execution_ctx_cls
                    ._apply_clickhouse_execution_options(
                        {'settings': {'max_execution_time': 99}},
                        s2,
                        compiled,
                    )
                )
                self.assertEqual(
                    merged['settings'],
                    {'max_execution_time': 99, 'async_insert': 1},
                )


class TypedClickHouseFunctionsTestCase(CompilationTestCase):
    def test_builtin_return_types_and_exact_case(self):
        t = Table(
            't',
            MetaData(),
            Column('s', types.String),
            Column('ts', types.DateTime),
        )
        cases = [
            (func.JSONExtractString(t.c.s, 'k'), 'JSONExtractString', types.String),
            (func.toString(1), 'toString', types.String),
            (func.lowerUTF8(t.c.s), 'lowerUTF8', types.String),
            (func.upperUTF8(t.c.s), 'upperUTF8', types.String),
            (func.replaceRegexpOne(t.c.s, 'a', 'b'), 'replaceRegexpOne', types.String),
            (func.replaceRegexpAll(t.c.s, 'a', 'b'), 'replaceRegexpAll', types.String),
            (func.formatDateTime(t.c.ts, '%Y'), 'formatDateTime', types.String),
            (func.hex(t.c.s), 'hex', types.String),
            (func.emptyArrayString(), 'emptyArrayString', types.Array),
            (func.emptyArrayUInt16(), 'emptyArrayUInt16', types.Array),
            (func.JSONExtractInt(t.c.s, 'n'), 'JSONExtractInt', types.Int64),
            (func.toUnixTimestamp64Milli(t.c.ts), 'toUnixTimestamp64Milli', types.Int64),
            (func.JSONExtractUInt(t.c.s, 'n'), 'JSONExtractUInt', types.UInt64),
            (func.generateSnowflakeID(), 'generateSnowflakeID', types.UInt64),
            (func.toUnixTimestamp(t.c.ts), 'toUnixTimestamp', types.UInt32),
            (func.JSONExtractBool(t.c.s, 'b'), 'JSONExtractBool', types.Boolean),
            (func.isValidJSON(t.c.s), 'isValidJSON', types.Boolean),
            (func.JSONHas(t.c.s, 'k'), 'JSONHas', types.Boolean),
            (func.startsWith(t.c.s, 'a'), 'startsWith', types.Boolean),
            (func.endsWith(t.c.s, 'z'), 'endsWith', types.Boolean),
            (func.toDate(t.c.ts), 'toDate', types.Date),
            (func.toMonday(t.c.ts), 'toMonday', types.Date),
            (func.toStartOfMonth(t.c.ts), 'toStartOfMonth', types.Date),
            (func.toStartOfHour(t.c.ts), 'toStartOfHour', types.DateTime),
            (func.toStartOfMinute(t.c.ts), 'toStartOfMinute', types.DateTime),
            (func.toStartOfDay(t.c.ts), 'toStartOfDay', types.DateTime),
            (func.toStartOfFiveMinutes(t.c.ts), 'toStartOfFiveMinutes', types.DateTime),
            (func.toStartOfTenMinutes(t.c.ts), 'toStartOfTenMinutes', types.DateTime),
            (func.toStartOfFifteenMinutes(t.c.ts), 'toStartOfFifteenMinutes', types.DateTime),
            (func.toDateTime64(t.c.ts, 3), 'toDateTime64', types.DateTime64),
            (func.fromUnixTimestamp64Milli(0), 'fromUnixTimestamp64Milli', types.DateTime64),
            (func.now64(3), 'now64', types.DateTime64),
        ]
        for expr, expected_name, expected_cls in cases:
            with self.subTest(fn=expected_name):
                self.assertEqual(expr.name, expected_name)
                self.assertIsInstance(expr.type, expected_cls)

        # in_external infers type without explicit type_=
        pred1 = in_external(func.toStartOfHour(t.c.ts), ['2026-01-01 00:00:00'])
        pred2 = in_external(func.JSONExtractString(t.c.s, 'k'), ['v'])
        self.assertIn('IN (SELECT', self.compile(select(t.c.s).where(pred1, pred2)))

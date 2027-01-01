import warnings

from sqlalchemy import Column, MetaData, bindparam, func
from sqlalchemy.sql.schema import Table as TableBase

from clickhouse_sqlalchemy import Table, select, types
from clickhouse_sqlalchemy.ext.clauses import Lambda, interval
from clickhouse_sqlalchemy.sql.external import (
    _has_external_data,
    external_table,
    in_external,
    not_in_external,
)
from clickhouse_sqlalchemy.sql.schema import ExternalTable
from tests.testcase import CompilationTestCase


def _flatten_key(obj):
    if isinstance(obj, tuple):
        for item in obj:
            yield from _flatten_key(item)
    else:
        yield obj


class SelectStatementCacheTestCase(CompilationTestCase):
    def _cache_key(self, stmt):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            cache_key = stmt._generate_cache_key()
        self.assertEqual(
            [str(w.message) for w in caught],
            [],
        )
        return cache_key

    def test_identical_clickhouse_select_shapes_share_cache_key(self):
        t = Table(
            't',
            MetaData(),
            Column('a', types.Int32),
            Column('b', types.Array(types.String)),
            Column('ts', types.DateTime),
        )
        make_stmt = lambda lim, days: (  # noqa: E731
            select(t.c.a)
            .final()
            .sample(0.25)
            .array_join(t.c.b)
            .prewhere(t.c.a > bindparam('min_a'))
            .where(t.c.ts >= func.now() - interval(days, 'DAY'))
            .group_by(t.c.a)
            .with_totals()
            .limit_by([t.c.a], limit=lim)
            .settings(max_execution_time=10)
        )
        k1 = self._cache_key(make_stmt(1, 7))
        k2 = self._cache_key(make_stmt(1, 7))
        k3 = self._cache_key(make_stmt(5, 7))
        self.assertIsNotNone(k1)
        self.assertEqual(k1.key, k2.key)
        # Distinct literal values inside interval(...) do not collide.
        k_other_days = self._cache_key(make_stmt(1, 30))
        self.assertNotEqual(k1.key, k_other_days.key)
        # limit_by uses a bindparam for limit so shape matches.
        self.assertEqual(k1.key, k3.key)

    def test_distinct_modifiers_produce_distinct_cache_keys(self):
        t = Table(
            't',
            MetaData(),
            Column('a', types.Int32),
            Column('b', types.Int32),
            Column('arr', types.Array(types.String)),
            Column('ts', types.DateTime),
        )
        variants = {
            'plain': select(t.c.a),
            'final': select(t.c.a).final(),
            'sample': select(t.c.a).sample(0.25),
            'prewhere': select(t.c.a).prewhere(t.c.a > 1),
            'where': select(t.c.a).where(t.c.a > 1),
            'array_join': select(t.c.a).array_join(t.c.arr),
            'left_array_join': select(t.c.a).left_array_join(t.c.arr),
            'limit_by_a': select(t.c.a).limit_by([t.c.a], limit=2),
            'limit_by_b': select(t.c.a).limit_by([t.c.b], limit=2),
            'limit_by_offset': select(t.c.a).limit_by(
                [t.c.a], limit=2, offset=1
            ),
            'with_cube': select(t.c.a).group_by(t.c.a).with_cube(),
            'with_rollup': select(t.c.a).group_by(t.c.a).with_rollup(),
            'with_totals': select(t.c.a).group_by(t.c.a).with_totals(),
            'interval_min': select(t.c.a).where(
                t.c.ts >= func.now() - interval(5, 'MINUTE')
            ),
            'interval_hour': select(t.c.a).where(
                t.c.ts >= func.now() - interval(5, 'HOUR')
            ),
            'join_all': select(t.c.a).join(
                t.alias('r'), t.c.a == t.alias('r').c.a, strictness='ALL'
            ),
            'join_any': select(t.c.a).join(
                t.alias('r'), t.c.a == t.alias('r').c.a, strictness='ANY'
            ),
        }
        seen = {}
        for name, stmt in variants.items():
            with self.subTest(variant=name):
                ck = self._cache_key(stmt)
                self.assertIsNotNone(ck)
                self.assertNotIn(
                    ck.key, seen, f'{name} collided with {seen.get(ck.key)}'
                )
                seen[ck.key] = name

    def test_settings_do_not_fragment_cache_keys(self):
        t = Table('t', MetaData(), Column('a', types.Int32))
        k_plain = self._cache_key(select(t.c.a))
        k_s1 = self._cache_key(
            select(t.c.a).settings(max_execution_time=10, log_comment='req-1')
        )
        k_s2 = self._cache_key(
            select(t.c.a).settings(max_execution_time=20, log_comment='req-2')
        )
        self.assertIsNotNone(k_plain)
        self.assertEqual(k_plain.key, k_s1.key)
        self.assertEqual(k_s1.key, k_s2.key)

    def test_lambda_opts_out_of_cache(self):
        t = Table(
            't', MetaData(), Column('arr', types.Array(types.Int32))
        )
        s1 = select(func.arrayExists(Lambda(lambda x: x > 1), t.c.arr))
        s2 = select(func.arrayExists(Lambda(lambda x: x > 2), t.c.arr))
        self.assertIsNone(self._cache_key(s1))
        self.assertIsNone(self._cache_key(s2))

    def test_external_tables_share_value_cache_key_without_pinning_data(self):
        t = Table('t', MetaData(), Column('id', types.String))

        # Deterministic unnamed in_external calls share 1 cache key.
        s1 = select(t.c.id).where(in_external(t.c.id, ['secret-a']))
        s2 = select(t.c.id).where(in_external(t.c.id, ['secret-b', 'secret-c']))
        k1 = self._cache_key(s1)
        k2 = self._cache_key(s2)
        self.assertIsNotNone(k1)
        self.assertEqual(k1.key, k2.key)

        # Named in_external / external_table calls share key when schema matches.
        s_named_1 = select(t.c.id).where(
            in_external(t.c.id, ['x'], name='scope')
        )
        s_named_2 = select(t.c.id).where(
            in_external(t.c.id, ['y'], name='scope')
        )
        kn1 = self._cache_key(s_named_1)
        kn2 = self._cache_key(s_named_2)
        self.assertEqual(kn1.key, kn2.key)

        # Cache key contains NO ExternalTable, external Table, or payload.
        for item in _flatten_key(k1.key):
            self.assertNotIsInstance(item, ExternalTable)
            if isinstance(item, TableBase):
                self.assertFalse(_has_external_data(item))
            self.assertNotEqual(item, 'secret-a')

        # in_external vs not_in_external produce distinct cache keys.
        s_not = select(t.c.id).where(not_in_external(t.c.id, ['secret-a']))
        self.assertNotEqual(k1.key, self._cache_key(s_not).key)

        # Manual Table(..., clickhouse_data=...) also uses value cache key.
        m_ext1 = Table(
            'manual_ext',
            MetaData(),
            Column('v', types.String),
            clickhouse_data=[('manual-1',)],
        )
        m_ext2 = Table(
            'manual_ext',
            MetaData(),
            Column('v', types.String),
            clickhouse_data=[('manual-2',)],
        )
        km1 = self._cache_key(select(t.c.id).where(t.c.id.in_(select(m_ext1.c.v))))
        km2 = self._cache_key(select(t.c.id).where(t.c.id.in_(select(m_ext2.c.v))))
        self.assertEqual(km1.key, km2.key)
        for item in _flatten_key(km1.key):
            if isinstance(item, TableBase):
                self.assertFalse(_has_external_data(item))

        # external_table() creates lightweight ExternalTable without MetaData.
        ext = external_table('ids', Column('id', types.String), data=['a'])
        self.assertIsInstance(ext, ExternalTable)
        self.assertFalse(hasattr(ext, 'metadata'))

import warnings

from sqlalchemy import Column, MetaData, bindparam, func

from clickhouse_sqlalchemy import Table, select, types
from clickhouse_sqlalchemy.ext.clauses import Lambda, interval
from clickhouse_sqlalchemy.sql.external import in_external
from tests.testcase import CompilationTestCase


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
            'settings_10': select(t.c.a).settings(max_execution_time=10),
            'settings_20': select(t.c.a).settings(max_execution_time=20),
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

    def test_lambda_opts_out_of_cache(self):
        t = Table(
            't', MetaData(), Column('arr', types.Array(types.Int32))
        )
        s1 = select(func.arrayExists(Lambda(lambda x: x > 1), t.c.arr))
        s2 = select(func.arrayExists(Lambda(lambda x: x > 2), t.c.arr))
        self.assertIsNone(self._cache_key(s1))
        self.assertIsNone(self._cache_key(s2))

    def test_in_external_distinct_tables_never_share_cache_key(self):
        t = Table('t', MetaData(), Column('id', types.String))
        s1 = select(t.c.id).where(in_external(t.c.id, ['a'], name='ext'))
        s2 = select(t.c.id).where(in_external(t.c.id, ['b'], name='ext'))
        k1 = self._cache_key(s1)
        k2 = self._cache_key(s2)
        self.assertIsNotNone(k1)
        self.assertIsNotNone(k2)
        self.assertNotEqual(k1.key, k2.key)

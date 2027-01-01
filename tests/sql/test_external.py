import uuid

from sqlalchemy import (
    Column,
    MetaData,
    bindparam,
    exc,
    literal_column,
    table,
    tuple_,
    union_all,
)

from clickhouse_sqlalchemy import Table, select, types
from clickhouse_sqlalchemy.drivers.http.base import ClickHouseDialect_http
from clickhouse_sqlalchemy.drivers.http.connector import (
    Cursor as HttpCursor,
)
from clickhouse_sqlalchemy.drivers.native.base import ClickHouseDialect_native
from clickhouse_sqlalchemy.sql.external import (
    collect_external_tables,
    external_table,
    in_external,
    not_in_external,
)
from tests.testcase import CompilationTestCase


class ExternalTableHelperTestCase(CompilationTestCase):
    def test_single_column_flat_and_tuple_data(self):
        ext_flat = external_table(
            'ids', Column('id', types.String), data=['a', 'b', 'c']
        )
        self.assertEqual(
            ext_flat.dialect_options['clickhouse']['data'],
            [('a',), ('b',), ('c',)],
        )

        ext_tup = external_table(
            'ids', Column('id', types.String), data=[('a',), ('b',)]
        )
        self.assertEqual(
            ext_tup.dialect_options['clickhouse']['data'],
            [('a',), ('b',)],
        )

    def test_single_column_deduplicate_preserves_order(self):
        ext = external_table(
            'ids',
            Column('id', types.String),
            data=['b', 'a', 'b', 'c', 'a'],
            deduplicate=True,
        )
        self.assertEqual(
            ext.dialect_options['clickhouse']['data'],
            [('b',), ('a',), ('c',)],
        )

    def test_single_column_tuple_type_wraps_tuples(self):
        ext = external_table(
            'pairs',
            Column('p', types.Tuple(types.Int32, types.String)),
            data=[(1, 'a'), (2, 'b')],
        )
        self.assertEqual(
            ext.dialect_options['clickhouse']['data'],
            [((1, 'a'),), ((2, 'b'),)],
        )

    def test_multi_column_external_table_and_validation(self):
        ext = external_table(
            'keys',
            Column('app_id', types.String),
            Column('compose_hash', types.String),
            data=[('a', 'h1'), ('b', 'h2'), ('a', 'h1')],
            deduplicate=True,
        )
        self.assertEqual(
            ext.dialect_options['clickhouse']['data'],
            [('a', 'h1'), ('b', 'h2')],
        )

        with self.assertRaises(exc.ArgumentError):
            external_table('empty_cols', data=[])

        with self.assertRaises(exc.ArgumentError):
            external_table('bad_str', Column('x', types.String), data='abc')

        with self.assertRaises(exc.ArgumentError):
            external_table(
                'bad_len',
                Column('a', types.String),
                Column('b', types.String),
                data=[('only_one',)],
            )

        with self.assertRaises(exc.ArgumentError):
            external_table(
                'bad_single_len',
                Column('a', types.String),
                data=[('too', 'many')],
            )

    def test_collect_external_tables_across_shapes(self):
        m = MetaData()
        main = Table('main', m, Column('x', types.Int32))
        ext1 = external_table('ext1', Column('x', types.Int32), data=[1, 2])
        ext2 = external_table('ext2', Column('x', types.Int32), data=[3, 4])
        # Normal table with clickhouse_cluster must NOT be collected.
        clustered = Table(
            'clustered', m, Column('x', types.Int32), clickhouse_cluster='c1'
        )

        cte = select(ext1.c.x).cte('c')
        subq = select(ext2.c.x).subquery('s')
        stmt = (
            select(main.c.x)
            .join(cte, main.c.x == cte.c.x)
            .join(clustered, main.c.x == clustered.c.x)
            .where(main.c.x.in_(select(subq.c.x)))
            .where(main.c.x.in_(select(ext1.c.x)))
        )
        collected = collect_external_tables(stmt)
        self.assertEqual(collected, [ext1, ext2])

        # CompoundSelect
        comp = union_all(
            select(main.c.x).where(main.c.x.in_(select(ext1.c.x))),
            select(main.c.x).where(main.c.x.in_(select(ext2.c.x))),
        )
        self.assertEqual(collect_external_tables(comp), [ext1, ext2])

    def test_collect_external_tables_detects_name_conflict(self):
        m = MetaData()
        main = Table('main', m, Column('x', types.Int32))
        ext1 = external_table('dup', Column('x', types.Int32), data=[1])
        ext2 = external_table('dup', Column('x', types.Int32), data=[2])
        stmt = (
            select(main.c.x)
            .where(main.c.x.in_(select(ext1.c.x)))
            .where(main.c.x.in_(select(ext2.c.x)))
        )
        with self.assertRaises(exc.ArgumentError):
            collect_external_tables(stmt)

        # Also conflict against explicit execution_options list.
        stmt_single = select(main.c.x).where(main.c.x.in_(select(ext1.c.x)))
        with self.assertRaises(exc.ArgumentError):
            collect_external_tables(stmt_single, existing=[ext2])

    def test_in_external_and_not_in_external_compilation(self):
        m = MetaData()
        t = Table(
            't',
            m,
            Column('id', types.UUID),
            Column('app_id', types.String),
            Column('compose_hash', types.String),
        )
        u1 = str(uuid.uuid4())
        pred_in = in_external(t.c.id, [u1, u1], name='ext_ids')
        stmt = select(t.c.id).where(pred_in)
        self.assertEqual(
            self.compile(stmt),
            'SELECT t.id FROM t WHERE t.id IN (SELECT ext_ids.v FROM ext_ids)',
        )
        collected = collect_external_tables(stmt)
        self.assertEqual(len(collected), 1)
        self.assertEqual(
            collected[0].dialect_options['clickhouse']['data'], [(u1,)]
        )

        pred_not_in = not_in_external(
            tuple_(t.c.app_id, t.c.compose_hash),
            [('a', 'h1'), ('b', 'h2')],
            name='ext_pairs',
        )
        stmt2 = select(t.c.id).prewhere(pred_not_in)
        self.assertEqual(
            self.compile(stmt2),
            'SELECT t.id FROM t PREWHERE ((t.app_id, t.compose_hash) '
            'NOT IN (SELECT ext_pairs.c0, ext_pairs.c1 FROM ext_pairs))',
        )

    def test_in_external_empty_and_unique_names(self):
        t = Table('t', MetaData(), Column('id', types.Int32))
        self.assertEqual(
            self.compile(select(t.c.id).where(in_external(t.c.id, []))),
            'SELECT t.id FROM t WHERE false',
        )
        self.assertEqual(
            self.compile(select(t.c.id).where(not_in_external(t.c.id, []))),
            'SELECT t.id FROM t WHERE true',
        )
        self.assertEqual(collect_external_tables(
            select(t.c.id).where(in_external(t.c.id, []))
        ), [])

        # Multiple unnamed in_external calls get distinct names.
        stmt = (
            select(t.c.id)
            .where(in_external(t.c.id, [1, 2]))
            .where(not_in_external(t.c.id, [3, 4]))
        )
        collected = collect_external_tables(stmt)
        self.assertEqual(len(collected), 2)
        self.assertNotEqual(collected[0].name, collected[1].name)

    def test_in_external_type_override_for_untyped_expr(self):
        untyped = literal_column('my_col')
        with self.assertRaises(exc.ArgumentError):
            in_external(untyped, ['a'])

        pred = in_external(untyped, ['a', 'b'], type_=types.String)
        stmt = select(untyped).select_from(table('t')).where(pred)
        collected = collect_external_tables(stmt)
        self.assertEqual(len(collected), 1)
        self.assertIsInstance(collected[0].c.v.type, types.String)

    def test_http_driver_rejects_external_tables(self):
        ext = external_table('ext', Column('x', types.Int32), data=[1])
        cursor = HttpCursor(connection=None)
        ctx = type('Ctx', (), {'execution_options': {'external_tables': [ext]}})()
        with self.assertRaises(NotImplementedError):
            cursor._prepare('SELECT 1', context=ctx)

    def test_max_expanding_in_size_fuse(self):
        t = Table('t', MetaData(), Column('x', types.Int32))
        dialect = ClickHouseDialect_native(max_expanding_in_size=3)

        # Within limit works.
        small = select(t.c.x).where(t.c.x.in_([1, 2, 3]))
        self.assertIn('IN', str(small.compile(
            dialect=dialect, compile_kwargs={'literal_binds': True}
        )))

        # Exceeds limit at compile time (literal_binds=True).
        big = select(t.c.x).where(t.c.x.in_([1, 2, 3, 4]))
        with self.assertRaises(exc.ArgumentError) as err:
            big.compile(dialect=dialect, compile_kwargs={'literal_binds': True})
        self.assertIn('in_external', str(err.exception))

        # Execution context validation catches runtime expanding bindparams.
        bp_stmt = select(t.c.x).where(
            t.c.x.in_(bindparam('ids', expanding=True))
        )
        compiled = bp_stmt.compile(dialect=dialect)
        ctx_cls = dialect.execution_ctx_cls
        with self.assertRaises(exc.ArgumentError):
            ctx_cls._validate_expanding_in_size(
                dialect, {}, compiled, [{'ids': [1, 2, 3, 4]}], []
            )

        # execution_options override (raise limit or disable with None).
        ctx_cls._validate_expanding_in_size(
            dialect,
            {'max_expanding_in_size': 10},
            compiled,
            [{'ids': [1, 2, 3, 4]}],
            [],
        )
        ctx_cls._validate_expanding_in_size(
            dialect,
            {'max_expanding_in_size': None},
            compiled,
            [{'ids': list(range(100))}],
            [],
        )

        # in_external is unaffected even when limit is 0.
        strict_dialect = ClickHouseDialect_native(max_expanding_in_size=0)
        ext_stmt = select(t.c.x).where(in_external(t.c.x, list(range(100))))
        ext_compiled = ext_stmt.compile(dialect=strict_dialect)
        strict_dialect.execution_ctx_cls._validate_expanding_in_size(
            strict_dialect, {}, ext_compiled, [{}], []
        )

        # Invalid max_expanding_in_size values rejected.
        for bad in (-1, True, '10'):
            with self.assertRaises(exc.ArgumentError):
                ClickHouseDialect_native(max_expanding_in_size=bad)

        # Works identically on HTTP dialect as well.
        http_dialect = ClickHouseDialect_http(max_expanding_in_size=2)
        with self.assertRaises(exc.ArgumentError):
            select(t.c.x).where(t.c.x.in_([1, 2, 3])).compile(
                dialect=http_dialect, compile_kwargs={'literal_binds': True}
            )

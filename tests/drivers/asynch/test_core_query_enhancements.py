import gc
import weakref
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import (
    Column,
    MetaData,
    bindparam,
    exc,
    func,
    insert,
    text,
    tuple_,
)
from sqlalchemy.ext.asyncio import create_async_engine

from clickhouse_sqlalchemy import (
    Lambda,
    Table,
    engines,
    external_table,
    in_external,
    interval,
    not_in_external,
    select,
    tuple_element,
    types as ch_types,
)
from tests.drivers.asynch._core_query_helpers import (
    _clickhouse_url,
    _drop,
    _engine,
    _table_name,
    _uuid,
)


@pytest.mark.asyncio
async def test_in_external_exceeding_max_query_size_and_edge_cases():
    table_name = _table_name('ext_uuids')
    meta = MetaData()
    tbl = Table(
        table_name,
        meta,
        Column('id', ch_types.UUID),
        Column('label', ch_types.String),
        engines.MergeTree(order_by='id'),
    )
    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            target_ids = [_uuid(i) for i in range(1, 6)]
            tricky_labels = [
                'plain',
                "it's quoted",
                r'back\slash',
                "both'\\and\nnewline",
                'unicode-ok',
            ]
            rows = [
                {'id': uid, 'label': lbl}
                for uid, lbl in zip(target_ids, tricky_labels)
            ]
            rows.append({'id': _uuid(99999), 'label': 'excluded'})
            await conn.execute(insert(tbl), rows)

        # > 6,600 UUIDs (~260+ KB SQL if inlined, exceeds max_query_size=262144)
        huge_ids = [
            _uuid(i) for i in range(1000, 7700)
        ] + [target_ids[0], target_ids[2], target_ids[0]]  # include dup

        async with engine.connect() as conn:
            # Verify raw IN literal size would exceed 262,144 bytes.
            raw_len = sum(len(x) + 4 for x in huge_ids)
            assert raw_len > 262_144

            # Auto-collected external table with explicit low max_query_size.
            stmt = (
                select(tbl.c.id, tbl.c.label)
                .where(in_external(tbl.c.id, huge_ids))
                .order_by(tbl.c.id)
                .settings(max_query_size=65536)
            )
            matched = (await conn.execute(stmt)).fetchall()
            assert [str(r.id) for r in matched] == [
                target_ids[0],
                target_ids[2],
            ]

            # not_in_external with huge list.
            stmt_not = (
                select(tbl.c.id)
                .where(not_in_external(tbl.c.id, huge_ids))
                .order_by(tbl.c.id)
            )
            remaining = [str(r.id) for r in (await conn.execute(stmt_not))]
            assert remaining == [
                target_ids[1],
                target_ids[3],
                target_ids[4],
                _uuid(99999),
            ]

            # Empty values return empty / all without sending external table.
            assert (
                await conn.execute(
                    select(tbl.c.id).where(in_external(tbl.c.id, []))
                )
            ).fetchall() == []
            assert len(
                (
                    await conn.execute(
                        select(tbl.c.id).where(not_in_external(tbl.c.id, []))
                    )
                ).fetchall()
            ) == 6

            # Single-quote / backslash strings & multiple in_external clauses.
            stmt_multi = (
                select(tbl.c.id, tbl.c.label)
                .where(
                    in_external(
                        tbl.c.label,
                        ["it's quoted", r'back\slash', "both'\\and\nnewline"],
                    )
                )
                .where(
                    not_in_external(tbl.c.id, [target_ids[3]])
                )
                .order_by(tbl.c.id)
            )
            multi_rows = (await conn.execute(stmt_multi)).fetchall()
            assert [r.label for r in multi_rows] == [
                "it's quoted",
                r'back\slash',
            ]
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_combined_teehouse_style_query():
    table_name = _table_name('teehouse_combined')
    meta = MetaData()
    tbl = Table(
        table_name,
        meta,
        Column('app_id', ch_types.String),
        Column('compose_hash', ch_types.String),
        Column('version', ch_types.UInt64),
        Column('updated_at', ch_types.DateTime),
        Column('meta_pair', ch_types.Tuple(ch_types.String, ch_types.Int32)),
        engines.ReplacingMergeTree('version', order_by=('app_id', 'compose_hash')),
    )
    engine = _engine()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        old = now - timedelta(days=30)
        recent = now - timedelta(hours=2)
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(tbl),
                [
                    {
                        'app_id': 'app-1',
                        'compose_hash': 'h1',
                        'version': 1,
                        'updated_at': recent,
                        'meta_pair': ('v1', 10),
                    },
                    {
                        'app_id': 'app-1',
                        'compose_hash': 'h1',
                        'version': 2,
                        'updated_at': recent,
                        'meta_pair': ('v2', 20),
                    },
                    {
                        'app_id': 'app-2',
                        'compose_hash': 'h2',
                        'version': 1,
                        'updated_at': recent,
                        'meta_pair': ('ok', 30),
                    },
                    {
                        'app_id': 'app-2',
                        'compose_hash': 'h2-old',
                        'version': 1,
                        'updated_at': old,
                        'meta_pair': ('stale', 40),
                    },
                    {
                        'app_id': 'app-3',
                        'compose_hash': 'h3',
                        'version': 1,
                        'updated_at': recent,
                        'meta_pair': ('skip', 50),
                    },
                ],
            )

        async with engine.connect() as conn:
            stmt = (
                select(
                    tbl.c.app_id,
                    tbl.c.compose_hash,
                    tuple_element(tbl.c.meta_pair, 1).label('tag'),
                    tuple_element(tbl.c.meta_pair, 2).label('score'),
                    func.toStartOfInterval(
                        tbl.c.updated_at, interval(5, 'MINUTE')
                    ).label('bucket'),
                )
                .final()
                .prewhere(
                    in_external(
                        tuple_(tbl.c.app_id, tbl.c.compose_hash),
                        [('app-1', 'h1'), ('app-2', 'h2'), ('app-2', 'h2-old')],
                    )
                )
                .where(
                    tbl.c.updated_at
                    >= func.now() - interval(bindparam('days'), 'DAY')
                )
                .order_by(tbl.c.app_id, tbl.c.version.desc())
                .limit_by([tbl.c.app_id], limit=1)
                .settings(
                    use_skip_indexes_on_data_read=0,
                    max_execution_time=10,
                    prefer_column_name_to_alias=1,
                )
            )
            rows = (await conn.execute(stmt, {'days': 7})).fetchall()
            assert [(r.app_id, r.compose_hash, r.tag, r.score) for r in rows] == [
                ('app-1', 'h1', 'v2', 20),
                ('app-2', 'h2', 'ok', 30),
            ]
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_lambda_with_bound_params_on_real_clickhouse():
    engine = _engine()
    try:
        async with engine.connect() as conn:
            arr_expr = func.array('alpha', 'beta', 'gamma')
            stmt = select(
                func.arrayExists(
                    Lambda(lambda x: x == bindparam('needle')),
                    arr_expr,
                ).label('exists'),
                func.arrayFirst(
                    Lambda(lambda x: x.startswith(bindparam('prefix'))),
                    arr_expr,
                ).label('first'),
            )
            row = (
                await conn.execute(stmt, {'needle': 'beta', 'prefix': 'g'})
            ).one()
            assert row.exists == 1
            assert row.first == 'gamma'

            row2 = (
                await conn.execute(stmt, {'needle': 'missing', 'prefix': 'z'})
            ).one()
            assert row2.exists == 0
            assert row2.first == ''
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_max_expanding_in_size_and_settings_override_live():
    table_name = _table_name('fuse_live')
    meta = MetaData()
    tbl = Table(
        table_name,
        meta,
        Column('id', ch_types.Int32),
        engines.MergeTree(order_by='id'),
    )
    engine = create_async_engine(
        _clickhouse_url(),
        max_expanding_in_size=3,
        connect_args={"settings": {"async_insert": 1, "wait_for_async_insert": 1}},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(tbl), [{'id': i} for i in range(1, 11)]
            )

        async with engine.connect() as conn:
            # Small IN list succeeds.
            small = (
                await conn.execute(
                    select(tbl.c.id)
                    .where(tbl.c.id.in_([1, 2, 3]))
                    .order_by(tbl.c.id)
                )
            ).scalars().all()
            assert small == [1, 2, 3]

            # Oversized IN list fails with ArgumentError (wrapped in
            # StatementError by SQLAlchemy's execution handler).
            with pytest.raises(
                exc.StatementError, match='in_external'
            ) as exc_info:
                await conn.execute(
                    select(tbl.c.id).where(tbl.c.id.in_([1, 2, 3, 4]))
                )
            assert isinstance(exc_info.value.orig, exc.ArgumentError)

            # in_external is unaffected regardless of size.
            ext_rows = (
                await conn.execute(
                    select(tbl.c.id)
                    .where(in_external(tbl.c.id, list(range(1, 11))))
                    .order_by(tbl.c.id)
                )
            ).scalars().all()
            assert ext_rows == list(range(1, 11))

            # Verify execution_options settings override statement .settings().
            # Setting max_result_rows=2 causes error unless overridden higher.
            stmt = select(tbl.c.id).settings(max_result_rows=2)
            with pytest.raises(Exception):
                await conn.execute(stmt)
            ok_rows = (
                await conn.execute(
                    stmt,
                    execution_options={'settings': {'max_result_rows': 100}},
                )
            ).scalars().all()
            assert len(ok_rows) == 10
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_statement_cache_isolation_with_external_tables_live():
    table_name = _table_name('cache_ext')
    meta = MetaData()
    tbl = Table(
        table_name,
        meta,
        Column('id', ch_types.Int32),
        Column('version', ch_types.UInt64),
        engines.ReplacingMergeTree('version', order_by='id'),
    )
    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(tbl), [{'id': i, 'version': 1} for i in range(1, 6)]
            )

        cache = {}
        async with engine.connect() as conn:
            cached_conn = await conn.execution_options(compiled_cache=cache)

            # Identical Select shape hits compiled cache.
            for val in (1, 2, 3):
                res = (
                    await cached_conn.execute(
                        select(tbl.c.id).where(tbl.c.id == val).final()
                    )
                ).scalars().all()
                assert res == [val]
            assert len(cache) == 1

            # Two distinct in_external calls with the same table name never
            # return stale data.
            r1 = (
                await cached_conn.execute(
                    select(tbl.c.id)
                    .where(in_external(tbl.c.id, [1, 2], name='ext_reuse'))
                    .order_by(tbl.c.id)
                )
            ).scalars().all()
            r2 = (
                await cached_conn.execute(
                    select(tbl.c.id)
                    .where(in_external(tbl.c.id, [4, 5], name='ext_reuse'))
                    .order_by(tbl.c.id)
                )
            ).scalars().all()
            assert r1 == [1, 2]
            assert r2 == [4, 5]

            # Mutating external_table's clickhouse_data between executions
            # still sends fresh data even on a cache hit!
            shared_ext = external_table(
                'ext_mut', Column('id', ch_types.Int32), data=[1, 3]
            )
            q_shared = (
                select(tbl.c.id)
                .where(tbl.c.id.in_(select(shared_ext.c.id)))
                .order_by(tbl.c.id)
            )
            cache_len_before = len(cache)
            assert (await cached_conn.execute(q_shared)).scalars().all() == [1, 3]
            shared_ext.dialect_options['clickhouse']['data'] = [(2,), (5,)]
            assert (await cached_conn.execute(q_shared)).scalars().all() == [2, 5]
            assert len(cache) == cache_len_before + 1

            # Sanity check plain text() still executes.
            assert (await cached_conn.execute(text('SELECT 1'))).scalar() == 1
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_gc_and_compiled_cache_stability_for_in_external_and_settings():
    from sqlalchemy.sql.schema import Table as TableBase
    from clickhouse_sqlalchemy.sql.external import _has_external_data
    from clickhouse_sqlalchemy.sql.schema import ExternalTable

    table_name = _table_name('gc_cache')
    meta = MetaData()
    tbl = Table(
        table_name,
        meta,
        Column('id', ch_types.Int32),
        Column('version', ch_types.UInt64),
        engines.ReplacingMergeTree('version', order_by='id'),
    )
    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(tbl), [{'id': i, 'version': 1} for i in range(1, 25)]
            )

        # 1. 20 distinct in_external calls share exactly 1 cache entry and
        #    return each call's own fresh rows.
        cache = {}
        async with engine.connect() as conn:
            cached_conn = await conn.execution_options(compiled_cache=cache)
            for i in range(1, 21):
                batch = [i, i + 1]
                rows = (
                    await cached_conn.execute(
                        select(tbl.c.id)
                        .where(in_external(tbl.c.id, batch))
                        .order_by(tbl.c.id)
                    )
                ).scalars().all()
                assert rows == batch
            assert len(cache) == 1

            # Verify no ExternalTable / external Table appears in cache keys.
            def _walk(obj):
                if isinstance(obj, tuple):
                    for item in obj:
                        yield from _walk(item)
                else:
                    yield obj

            for ck in cache:
                for item in _walk(ck):
                    assert not isinstance(item, ExternalTable)
                    if isinstance(item, TableBase):
                        assert not _has_external_data(item)

        # 2. 20 distinct .settings(log_comment=...) calls share 1 cache entry.
        settings_cache = {}
        async with engine.connect() as conn:
            cached_conn = await conn.execution_options(
                compiled_cache=settings_cache
            )
            for i in range(20):
                rows = (
                    await cached_conn.execute(
                        select(tbl.c.id)
                        .where(tbl.c.id <= 5)
                        .settings(log_comment=f'req-{i}', max_result_rows=50)
                    )
                ).scalars().all()
                assert len(rows) == 5
            assert len(settings_cache) == 1

            # Per-call setting still takes effect on cache hit (max_result_rows=1
            # rejects the 5-row result; 0 means unlimited in ClickHouse).
            with pytest.raises(Exception):
                await cached_conn.execute(
                    select(tbl.c.id)
                    .where(tbl.c.id <= 5)
                    .settings(max_result_rows=1, result_overflow_mode='throw')
                )
            assert len(settings_cache) == 1

        # 3. 100 in_external calls create zero cyclic GC garbage.
        gc.collect()
        ext_refs = []
        for i in range(100):
            pred = in_external(tbl.c.id, [i, i + 1])
            ext_refs.append(weakref.ref(pred))
            del pred
        # ExternalTable has no MetaData cycles; refcount drops them immediately.
        assert all(r() is None for r in ext_refs)
    finally:
        await _drop(engine, table_name)
        await engine.dispose()

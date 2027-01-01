from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import uuid

import pytest
from sqlalchemy import (
    Column,
    MetaData,
    and_,
    bindparam,
    case,
    cast,
    exists,
    func,
    insert,
    literal,
    literal_column,
    null,
    or_,
    tuple_,
)

from clickhouse_sqlalchemy import (
    Lambda,
    Table,
    engines,
    external_table,
    in_external,
    not_in_external,
    select,
    tuple_element,
    types as ch_types,
)
from tests.drivers.asynch._core_query_helpers import (
    _drop,
    _engine,
    _table_name,
)


def _make_usage_meter(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('instance_id', ch_types.String),
        Column('project_id', ch_types.Int64),
        Column('team_id', ch_types.Int64),
        Column('timestamp', ch_types.DateTime),
        Column('event_type', ch_types.String),
        Column('cost', ch_types.Decimal(18, 6)),
        Column('details', ch_types.String),
        Column('usage_type', ch_types.String),
        Column('billing_start', ch_types.DateTime),
        Column('billing_end', ch_types.DateTime),
        Column('duration_minutes', ch_types.Nullable(ch_types.Float64)),
        Column('billing_key', ch_types.String),
        Column('billing_hour', ch_types.DateTime),
        Column('billing_day', ch_types.Date),
        Column('instance_type', ch_types.String),
        Column('hourly_rate', ch_types.Float64),
        Column('billing_period', ch_types.String),
        Column('version', ch_types.UInt64),
        engines.ReplacingMergeTree(
            'version',
            order_by=('team_id', 'instance_id', 'billing_start', 'usage_type'),
        ),
    )


def _make_monthly_totals(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('team_id', ch_types.Int64),
        Column('month', ch_types.Date),
        Column('total_cost', ch_types.Decimal(18, 6)),
        Column('usage_minutes', ch_types.Float64),
        Column('version', ch_types.UInt64),
        engines.ReplacingMergeTree('version', order_by=('team_id', 'month')),
    )


def _make_instance_events(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('instance_id', ch_types.String),
        Column('team_id', ch_types.Int64),
        Column('event_type', ch_types.String),
        Column('timestamp', ch_types.DateTime),
        Column('correlation_id', ch_types.String),
        Column('operation_payload', ch_types.String),
        Column('triggered_by', ch_types.Int64),
        engines.MergeTree(order_by=('instance_id', 'timestamp')),
    )


def _make_activity_logs(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('request_date', ch_types.Date),
        Column('request_time', ch_types.DateTime),
        Column('http_method', ch_types.String),
        Column('request_path', ch_types.String),
        Column('response_code', ch_types.Int32),
        engines.MergeTree(order_by=('request_date', 'request_time')),
    )


def _make_payment_webhooks(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('id', ch_types.String),
        Column('type', ch_types.String),
        Column('created_at', ch_types.DateTime),
        Column('payload', ch_types.String),
        Column('related_user_id', ch_types.Nullable(ch_types.Int64)),
        Column('actor_user_id', ch_types.Nullable(ch_types.Int64)),
        engines.MergeTree(order_by=('created_at', 'id')),
    )


def _make_admission_resets(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('actor_user_id', ch_types.Int64),
        Column('reset_id', ch_types.String),
        Column('reset_by', ch_types.Int64),
        Column('reason', ch_types.String),
        Column('reset_at', ch_types.DateTime),
        engines.MergeTree(order_by=('actor_user_id', 'reset_id', 'reset_at')),
    )


def _make_api_spend_logs(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('request_id', ch_types.String),
        Column('user_id', ch_types.Int64),
        Column('key_id', ch_types.Int64),
        Column('timestamp', ch_types.DateTime64(3, 'UTC')),
        Column('model', ch_types.String),
        Column('provider', ch_types.String),
        Column('endpoint', ch_types.String),
        Column('input_tokens', ch_types.UInt64),
        Column('output_tokens', ch_types.UInt64),
        Column('cache_read_input_tokens', ch_types.UInt64),
        Column('cache_creation_input_tokens', ch_types.UInt64),
        Column('image_count', ch_types.UInt64),
        Column('audio_seconds', ch_types.Float64),
        Column('total_cost', ch_types.Decimal(18, 6)),
        Column('input_cost', ch_types.Decimal(18, 6)),
        Column('output_cost', ch_types.Decimal(18, 6)),
        engines.MergeTree(order_by=('user_id', 'timestamp', 'request_id')),
    )


def _make_recharge_events(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('event_id', ch_types.String),
        Column('transaction_id', ch_types.String),
        Column('timestamp', ch_types.DateTime64(3, 'UTC')),
        Column('user_id', ch_types.Int64),
        Column('current_credits', ch_types.Float64),
        Column('target_credits', ch_types.Float64),
        Column('transfer_amount', ch_types.Float64),
        Column('user_balance_before', ch_types.Float64),
        Column('user_balance_after', ch_types.Float64),
        engines.MergeTree(order_by=('user_id', 'timestamp')),
    )


def _usage_row(
    idx: int,
    instance_id: str,
    team_id: int,
    project_id: int,
    usage_type: str,
    event_type: str,
    cost: str,
    billing_start: datetime,
    duration_minutes: float | None = 60.0,
    instance_type: str = 'standard.small',
    billing_period: str = 'hourly',
    billing_key: str | None = None,
    version: int = 1,
    timestamp: datetime | None = None,
    billing_end: datetime | None = None,
) -> dict:
    b_end = billing_end or (billing_start + timedelta(hours=1))
    b_hour = billing_start.replace(minute=0, second=0, microsecond=0)
    b_key = (
        billing_key
        if billing_key is not None
        else f'{instance_id}:{usage_type}:{b_hour.isoformat()}'
    )
    return {
        'snowflake_id': idx,
        'instance_id': instance_id,
        'project_id': project_id,
        'team_id': team_id,
        'timestamp': timestamp or b_end,
        'event_type': event_type,
        'cost': Decimal(cost),
        'details': '{}',
        'usage_type': usage_type,
        'billing_start': billing_start,
        'billing_end': b_end,
        'duration_minutes': duration_minutes,
        'billing_key': b_key,
        'billing_hour': b_hour,
        'billing_day': b_hour.date(),
        'instance_type': instance_type,
        'hourly_rate': 0.5,
        'billing_period': billing_period,
        'version': version,
    }


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


async def _snowflake_expr(conn):
    """Return generateSnowflakeID() on ClickHouse versions that provide it."""
    sys_fns = Table(
        'functions',
        MetaData(),
        Column('name', ch_types.String),
        schema='system',
    )
    has_fn = (
        await conn.execute(
            select(func.count())
            .select_from(sys_fns)
            .where(sys_fns.c.name == 'generateSnowflakeID')
        )
    ).scalar_one()
    if has_fn:
        return func.generateSnowflakeID()
    return func.cityHash64(func.generateUUIDv4())


async def _server_major_version(conn) -> int:
    ver = (await conn.execute(select(func.version()))).scalar_one()
    return int(str(ver).split('.')[0])


@pytest.mark.asyncio
async def test_monthly_totals_and_usage_meter_summaries():
    monthly_name = _table_name('monthly_totals')
    usage_name = _table_name('usage_meter_sum')
    meta = MetaData()
    monthly = _make_monthly_totals(monthly_name, meta)
    usage = _make_usage_meter(usage_name, meta)
    engine = _engine()
    try:
        now = _now_naive()
        cur_hour = now.replace(minute=0, second=0) - timedelta(hours=2)
        prev_month = (cur_hour.replace(day=1) - timedelta(days=1)).replace(
            day=15, hour=10, minute=0, second=0
        )
        m1 = cur_hour.replace(day=1).date()
        m0 = prev_month.replace(day=1).date()

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(monthly),
                [
                    {
                        'team_id': 10,
                        'month': m0,
                        'total_cost': Decimal('10.000000'),
                        'usage_minutes': 120.0,
                        'version': 1,
                    },
                    {
                        'team_id': 10,
                        'month': m0,
                        'total_cost': Decimal('12.500000'),
                        'usage_minutes': 180.0,
                        'version': 2,
                    },
                    {
                        'team_id': 10,
                        'month': m1,
                        'total_cost': Decimal('20.000000'),
                        'usage_minutes': 240.0,
                        'version': 1,
                    },
                ],
            )
            await conn.execute(
                insert(usage),
                [
                    _usage_row(
                        1, 'inst-1', 10, 101, 'compute', 'hourly.billing',
                        '2.500000', cur_hour,
                    ),
                    _usage_row(
                        2, 'inst-1', 10, 101, 'disk', 'hourly.disk_billing',
                        '0.500000', cur_hour,
                    ),
                    _usage_row(
                        3, 'inst-2', 10, 102, 'compute', 'shutdown.billing',
                        '3.000000', prev_month,
                    ),
                    _usage_row(
                        4, 'inst-3', 20, 201, 'compute', 'hourly.billing',
                        '9.000000', cur_hour,
                    ),
                ],
            )

        async with engine.connect() as conn:
            # 1. billing_summary.py: _fetch_ch_usage (FINAL + formatDateTime)
            q_summary = (
                select(
                    func.formatDateTime(monthly.c.month, '%Y-%m').label('m'),
                    monthly.c.total_cost,
                    (monthly.c.usage_minutes / 60).label('usage_hours'),
                )
                .final()
                .where(monthly.c.team_id == bindparam('team_id'))
                .order_by(monthly.c.month)
            )
            rows = (await conn.execute(q_summary, {'team_id': 10})).fetchall()
            assert len(rows) == 2
            assert rows[0].m == m0.strftime('%Y-%m')
            assert rows[0].total_cost == Decimal('12.500000')
            assert rows[0].usage_hours == pytest.approx(3.0)

            # 2. admin/workspaces/usage.py: get_workspace_daily_usage
            day_expr = func.toDate(usage.c.billing_start)
            q_daily = (
                select(
                    day_expr.label('day'),
                    func.sum(
                        case((usage.c.usage_type == 'compute', usage.c.cost),
                             else_=0)
                    ).label('compute_cost'),
                    func.sum(
                        case((usage.c.usage_type == 'disk', usage.c.cost),
                             else_=0)
                    ).label('disk_cost'),
                    func.sum(usage.c.cost).label('total_cost'),
                    (func.sum(usage.c.duration_minutes) / 60).label(
                        'usage_hours'
                    ),
                )
                .prewhere(usage.c.team_id == bindparam('team_id'))
                .where(usage.c.billing_start >= bindparam('window_start'))
                .group_by(day_expr)
                .order_by(day_expr.desc())
            )
            daily = (
                await conn.execute(
                    q_daily,
                    {
                        'team_id': 10,
                        'window_start': cur_hour - timedelta(days=2),
                    },
                )
            ).fetchall()
            assert len(daily) == 1
            assert daily[0].compute_cost == Decimal('2.500000')
            assert daily[0].disk_cost == Decimal('0.500000')
            assert daily[0].total_cost == Decimal('3.000000')

            # 3. admin/workspaces/usage.py: get_workspace_spending_comparison
            month_expr = func.toStartOfMonth(usage.c.billing_start)
            q_cmp = (
                select(
                    month_expr.label('month'),
                    usage.c.usage_type,
                    func.sum(usage.c.cost).label('total_cost'),
                    (func.sum(usage.c.duration_minutes) / 60).label(
                        'total_hours'
                    ),
                )
                .prewhere(usage.c.team_id == bindparam('team_id'))
                .where(usage.c.billing_start >= bindparam('window_start'))
                .group_by(month_expr, usage.c.usage_type)
                .order_by(month_expr.desc(), usage.c.usage_type)
            )
            cmp_rows = (
                await conn.execute(
                    q_cmp,
                    {'team_id': 10, 'window_start': prev_month.replace(day=1)},
                )
            ).fetchall()
            assert len(cmp_rows) == 3

            # 4. admin/workspaces/usage.py: get_workspace_monthly_usage
            q_monthly = (
                select(
                    month_expr.label('month'),
                    func.sum(
                        case((usage.c.usage_type == 'compute', usage.c.cost),
                             else_=0)
                    ).label('compute_cost'),
                    func.sum(
                        case((usage.c.usage_type == 'disk', usage.c.cost),
                             else_=0)
                    ).label('disk_cost'),
                    func.sum(usage.c.cost).label('total_cost'),
                    (func.sum(usage.c.duration_minutes) / 60).label(
                        'usage_hours'
                    ),
                )
                .prewhere(usage.c.team_id == bindparam('team_id'))
                .where(usage.c.billing_start >= bindparam('window_start'))
                .group_by(month_expr)
                .order_by(month_expr.desc())
            )
            m_rows = (
                await conn.execute(
                    q_monthly,
                    {'team_id': 10, 'window_start': prev_month.replace(day=1)},
                )
            ).fetchall()
            assert len(m_rows) == 2

            # 5. workspace/apps/usage.py: get_app_usage (single & multi-id)
            app_cols = (
                usage.c.instance_id,
                usage.c.project_id,
                usage.c.team_id,
                usage.c.timestamp,
                usage.c.event_type,
                usage.c.cost,
                usage.c.details,
                usage.c.usage_type,
                usage.c.billing_start,
                usage.c.billing_end,
                usage.c.duration_minutes,
                usage.c.billing_key,
                usage.c.billing_hour,
                usage.c.billing_day,
            )
            q_app_single = (
                select(*app_cols)
                .where(
                    usage.c.team_id == bindparam('team_id'),
                    usage.c.project_id == bindparam('project_id'),
                    usage.c.billing_start >= bindparam('start_date'),
                    usage.c.billing_end <= bindparam('end_date'),
                )
                .order_by(usage.c.timestamp.desc())
                .limit(bindparam('lim'))
                .offset(bindparam('off'))
            )
            s_rows = (
                await conn.execute(
                    q_app_single,
                    {
                        'team_id': 10,
                        'project_id': 101,
                        'start_date': cur_hour - timedelta(days=1),
                        'end_date': cur_hour + timedelta(days=1),
                        'lim': 10,
                        'off': 0,
                    },
                )
            ).fetchall()
            assert len(s_rows) == 2

            q_app_multi = (
                select(*app_cols)
                .where(
                    usage.c.team_id == 10,
                    in_external(usage.c.instance_id, ['inst-1', 'inst-2']),
                    usage.c.billing_start >= prev_month - timedelta(days=1),
                    usage.c.billing_end <= cur_hour + timedelta(days=1),
                )
                .order_by(usage.c.timestamp.desc())
                .limit(50)
                .offset(0)
            )
            assert len((await conn.execute(q_app_multi)).fetchall()) == 3

            # 6. get_workspace_usage_estimate.py: _get_spend_sum_last_hours
            q_est = select(func.coalesce(func.sum(usage.c.cost), 0)).where(
                usage.c.team_id == bindparam('team_id'),
                usage.c.billing_start >= bindparam('window_start'),
            )
            est = (
                await conn.execute(
                    q_est,
                    {
                        'team_id': 10,
                        'window_start': cur_hour - timedelta(hours=1),
                    },
                )
            ).scalar()
            assert est == Decimal('3.000000')

            # 7. usage_repository.py: get_metered_usages (multi PREWHERE)
            u_date = func.toDate(usage.c.billing_start)
            q_repo = (
                select(
                    usage.c.instance_id,
                    u_date.label('usage_date'),
                    usage.c.usage_type,
                    usage.c.instance_type,
                    (func.sum(usage.c.duration_minutes) / 60.0).label(
                        'usage_hours'
                    ),
                    func.sum(usage.c.cost).label('estimated_cost'),
                )
                .prewhere(
                    usage.c.team_id == bindparam('team_id'),
                    usage.c.billing_start >= bindparam('start_date'),
                    usage.c.billing_start < bindparam('end_date_exclusive'),
                )
                .group_by(
                    usage.c.instance_id,
                    literal_column('usage_date'),
                    usage.c.usage_type,
                    usage.c.instance_type,
                )
                .order_by(
                    literal_column('usage_date'),
                    usage.c.instance_id,
                    usage.c.instance_type,
                )
            )
            r_rows = (
                await conn.execute(
                    q_repo,
                    {
                        'team_id': 10,
                        'start_date': cur_hour.date(),
                        'end_date_exclusive': (
                            cur_hour.date() + timedelta(days=1)
                        ),
                    },
                )
            ).fetchall()
            assert len(r_rows) == 2

            # 8. record_usage.py: _has_metered_usage_for_retry_payload
            q_retry_exact = select(func.count()).select_from(usage).where(
                usage.c.event_type == 'shutdown.billing',
                in_external(usage.c.instance_id, ['inst-2']),
                usage.c.billing_start == prev_month,
                usage.c.billing_end == prev_month + timedelta(hours=1),
            )
            assert (await conn.execute(q_retry_exact)).scalar() == 1

            q_retry_range = select(func.count()).select_from(usage).where(
                usage.c.event_type == 'hourly.billing',
                in_external(usage.c.instance_id, ['inst-1']),
                usage.c.billing_start >= cur_hour - timedelta(minutes=10),
                usage.c.billing_end <= cur_hour + timedelta(hours=2),
            )
            assert (await conn.execute(q_retry_range)).scalar() == 1

            # 9. metrics_sources.py: fetch_billing_tick_timestamps
            q_ticks = (
                select(
                    usage.c.event_type,
                    func.max(usage.c.timestamp).label('window_end'),
                )
                .where(
                    in_external(
                        usage.c.event_type,
                        ['hourly.billing', 'hourly.disk_billing'],
                    ),
                    usage.c.timestamp <= func.now64(3),
                )
                .group_by(usage.c.event_type)
            )
            ticks = dict((await conn.execute(q_ticks)).fetchall())
            assert set(ticks.keys()) == {
                'hourly.billing',
                'hourly.disk_billing',
            }
    finally:
        await _drop(engine, monthly_name)
        await _drop(engine, usage_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_billing_queries_repair_and_gap_detection():
    usage_name = _table_name('usage_meter_ops')
    meta = MetaData()
    usage = _make_usage_meter(usage_name, meta)
    engine = _engine()
    try:
        now = _now_naive()
        t0 = now.replace(minute=0, second=0) - timedelta(hours=3)
        t1 = t0 + timedelta(hours=1)
        t2 = t1 + timedelta(hours=1)

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            # billing_query_repository.py: insert_metered_usage_batch
            await conn.execute(
                insert(usage),
                [
                    _usage_row(
                        1, 'inst-a', 1, 10, 'compute', 'hourly.billing',
                        '1.000000', t0, version=1,
                    ),
                    _usage_row(
                        2, 'inst-a', 1, 10, 'compute', 'hourly.billing',
                        '1.500000', t0, version=2,
                    ),
                    _usage_row(
                        3, 'inst-a', 1, 10, 'disk', 'hourly.disk_billing',
                        '0.250000', t0, version=1,
                    ),
                    _usage_row(
                        4, 'inst-a', 1, 10, 'compute', 'shutdown.billing',
                        '0.750000', t1, version=1,
                    ),
                    _usage_row(
                        5, 'inst-b', 1, 10, 'compute', 'hourly.billing',
                        '0.000000', t0, version=1,
                    ),
                    _usage_row(
                        6, 'inst-b', 1, 10, 'disk', 'hourly.disk_billing',
                        '0.400000', t1, version=1,
                    ),
                    _usage_row(
                        7, 'inst-c', 2, 20, 'compute', 'hourly.billing',
                        '5.000000', t0, version=1,
                    ),
                ],
            )

        async with engine.connect() as conn:
            # billing_queries.py: get_monthly_total
            q_month = select(func.sum(usage.c.cost).label('total')).where(
                in_external(usage.c.instance_id, ['inst-a', 'inst-b']),
                usage.c.timestamp >= t0,
            )
            assert (await conn.execute(q_month)).scalar() == Decimal(
                '3.900000'
            )

            # billing_queries.py: get_seven_days_total
            q_7d = select(func.sum(usage.c.cost).label('total_7d')).where(
                in_external(usage.c.instance_id, ['inst-a', 'inst-b']),
                usage.c.timestamp >= t1,
            )
            assert (await conn.execute(q_7d)).scalar() == Decimal('3.900000')

            # billing_queries.py: get_daily_usage_breakdown
            day_col = func.toDate(usage.c.timestamp).label('day')
            sum_cost = func.sum(usage.c.cost).label('total_cost')
            q_breakdown = (
                select(usage.c.instance_id.label('inst_id'), day_col, sum_cost)
                .where(in_external(usage.c.instance_id, ['inst-a', 'inst-b']))
                .group_by(literal_column('inst_id'), literal_column('day'))
                .order_by(
                    literal_column('day').desc(),
                    literal_column('total_cost').desc(),
                )
                .limit(49)
            )
            bd = (await conn.execute(q_breakdown)).fetchall()
            assert bd[0].inst_id == 'inst-a'

            # billing_queries.py: get_instance_spending (HAVING)
            q_inst = (
                select(usage.c.instance_id.label('inst_id'), sum_cost)
                .where(
                    in_external(usage.c.instance_id, ['inst-a', 'inst-b']),
                    usage.c.timestamp >= t0,
                )
                .group_by(literal_column('inst_id'))
                .having(sum_cost > 0)
                .order_by(literal_column('total_cost').desc())
            )
            inst_rows = (await conn.execute(q_inst)).fetchall()
            assert [r.inst_id for r in inst_rows] == ['inst-a', 'inst-b']

            # billing_queries.py: get_single_instance_daily_usage
            q_single = (
                select(day_col, sum_cost)
                .where(usage.c.instance_id == bindparam('inst_id'))
                .group_by(literal_column('day'))
                .order_by(literal_column('day').desc())
                .limit(7)
            )
            single_rows = (
                await conn.execute(q_single, {'inst_id': 'inst-a'})
            ).fetchall()
            assert len(single_rows) == 1

            # billing_queries.py: has_shutdown_billing_event
            q_shut = (
                select(func.count().label('cnt'))
                .select_from(usage)
                .where(
                    usage.c.instance_id == 'inst-a',
                    usage.c.event_type == 'shutdown.billing',
                )
            )
            assert (await conn.execute(q_shut)).scalar() == 1

            # billing_query_repository.py: get_previous_disk_windows
            q_disk = (
                select(
                    usage.c.instance_id,
                    usage.c.team_id,
                    usage.c.billing_end,
                    func.min(usage.c.billing_start),
                )
                .where(
                    in_external(usage.c.instance_id, ['inst-a', 'inst-b']),
                    usage.c.usage_type == 'disk',
                    usage.c.event_type == 'hourly.disk_billing',
                    usage.c.billing_end >= t1,
                    usage.c.billing_end < t2 + timedelta(hours=1),
                )
                .group_by(
                    usage.c.instance_id, usage.c.team_id, usage.c.billing_end
                )
            )
            disk_rows = (await conn.execute(q_disk)).fetchall()
            assert len(disk_rows) == 2

            # billing_query_repository.py:
            # classify_duplicate_billing_record_indexes (multi-scope external)
            q_dup_multi = select(
                usage.c.instance_id,
                usage.c.usage_type,
                usage.c.billing_start,
                usage.c.billing_end,
                usage.c.event_type,
            ).where(
                in_external(
                    usage.c.instance_id,
                    ['inst-a', 'inst-b'],
                    name='dup_inst',
                ),
                in_external(
                    usage.c.usage_type,
                    ['compute', 'disk'],
                    name='dup_type',
                ),
                in_external(
                    func.toStartOfHour(usage.c.billing_start),
                    [t0, t1],
                    name='dup_hours',
                    type_=ch_types.DateTime,
                ),
            )
            assert len((await conn.execute(q_dup_multi)).fetchall()) >= 5

            # Tuple variant for exact (instance, usage_type, billing_hour)
            q_dup_tuple = select(
                usage.c.instance_id, usage.c.usage_type
            ).where(
                in_external(
                    tuple_(
                        usage.c.instance_id,
                        usage.c.usage_type,
                        func.toStartOfHour(usage.c.billing_start),
                    ),
                    [('inst-a', 'compute', t0), ('inst-b', 'disk', t1)],
                    name='dup_tuple',
                    type_=(
                        ch_types.String,
                        ch_types.String,
                        ch_types.DateTime,
                    ),
                )
            )
            assert len((await conn.execute(q_dup_tuple)).fetchall()) >= 2

            # billing_repair_repository.py: get_hourly_usage
            # (bindparam instead of f-string + argMax(..., version) subquery)
            hr_expr = func.toStartOfHour(usage.c.billing_start)
            repair_inner = (
                select(
                    usage.c.instance_id,
                    usage.c.usage_type,
                    usage.c.event_type,
                    hr_expr.label('billing_hour'),
                    func.argMax(usage.c.project_id, usage.c.version).label(
                        'project_id'
                    ),
                    func.argMax(usage.c.team_id, usage.c.version).label(
                        'team_id'
                    ),
                    func.argMax(usage.c.cost, usage.c.version).label('cost'),
                    func.argMax(usage.c.details, usage.c.version).label(
                        'details'
                    ),
                    func.argMax(usage.c.billing_start, usage.c.version).label(
                        'latest_billing_start'
                    ),
                    func.argMax(usage.c.billing_end, usage.c.version).label(
                        'latest_billing_end'
                    ),
                    func.argMax(
                        usage.c.duration_minutes, usage.c.version
                    ).label('duration_minutes'),
                    func.argMax(usage.c.hourly_rate, usage.c.version).label(
                        'hourly_rate'
                    ),
                    func.argMax(usage.c.instance_type, usage.c.version).label(
                        'instance_type'
                    ),
                    func.argMax(usage.c.billing_key, usage.c.version).label(
                        'billing_key'
                    ),
                    func.argMax(usage.c.billing_period, usage.c.version).label(
                        'billing_period'
                    ),
                )
                .where(
                    usage.c.event_type == bindparam('ev_type'),
                    hr_expr >= bindparam('tick_start'),
                    hr_expr < bindparam('tick_end'),
                )
                .group_by(
                    usage.c.instance_id,
                    literal_column('billing_hour'),
                    usage.c.usage_type,
                    usage.c.event_type,
                )
                .subquery('latest_hourly')
            )
            q_repair = (
                select(
                    repair_inner.c.instance_id,
                    repair_inner.c.project_id,
                    repair_inner.c.team_id,
                    repair_inner.c.cost,
                    repair_inner.c.details,
                    repair_inner.c.usage_type,
                    repair_inner.c.latest_billing_start.label('billing_start'),
                    repair_inner.c.latest_billing_end.label('billing_end'),
                    repair_inner.c.duration_minutes,
                    repair_inner.c.hourly_rate,
                    repair_inner.c.instance_type,
                    repair_inner.c.billing_period,
                )
                .where(
                    repair_inner.c.latest_billing_start
                    >= bindparam('tick_start'),
                    repair_inner.c.latest_billing_start
                    < bindparam('tick_end'),
                    repair_inner.c.billing_key != '',
                    repair_inner.c.billing_period == 'hourly',
                    repair_inner.c.cost > 0,
                )
                .order_by(
                    repair_inner.c.instance_id, repair_inner.c.usage_type
                )
            )
            rep_rows = (
                await conn.execute(
                    q_repair,
                    {
                        'ev_type': 'hourly.billing',
                        'tick_start': t0,
                        'tick_end': t1,
                    },
                )
            ).fetchall()
            assert [(r.instance_id, r.cost) for r in rep_rows] == [
                ('inst-a', Decimal('1.500000')),
                ('inst-c', Decimal('5.000000')),
            ]

            # detect_hourly_billing_gaps.py: _chargeable_metered_usages
            q_gaps = (
                select(repair_inner.c.billing_key, repair_inner.c.instance_id)
                .where(
                    repair_inner.c.latest_billing_start
                    >= bindparam('tick_start'),
                    repair_inner.c.latest_billing_start
                    < bindparam('tick_end'),
                    repair_inner.c.cost > 0,
                    repair_inner.c.billing_key != '',
                    repair_inner.c.billing_period == 'hourly',
                )
            )
            gap_rows = (
                await conn.execute(
                    q_gaps,
                    {
                        'ev_type': 'hourly.billing',
                        'tick_start': t0,
                        'tick_end': t1,
                    },
                )
            ).fetchall()
            assert {r.instance_id for r in gap_rows} == {'inst-a', 'inst-c'}

            # detect_hourly_billing_gaps.py: _hourly_billing_row_counts
            q_counts = (
                select(usage.c.event_type, func.count().label('row_count'))
                .where(
                    in_external(
                        usage.c.event_type,
                        ['hourly.billing', 'hourly.disk_billing'],
                    ),
                    hr_expr >= bindparam('hour_start'),
                    hr_expr < bindparam('hour_end'),
                )
                .group_by(usage.c.event_type)
            )
            cnt_map = dict(
                (
                    await conn.execute(
                        q_counts, {'hour_start': t0, 'hour_end': t1}
                    )
                ).fetchall()
            )
            assert cnt_map['hourly.disk_billing'] == 1
    finally:
        await _drop(engine, usage_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_invoice_summaries_and_external_window_exclusion():
    usage_name = _table_name('usage_meter_inv')
    meta = MetaData()
    usage = _make_usage_meter(usage_name, meta)
    engine = _engine()
    try:
        base = datetime(2026, 3, 1, 0, 0, 0)
        rows = [
            _usage_row(
                1, 'inst-keep', 7, 1, 'compute', 'hourly.billing',
                '2.000000', base + timedelta(hours=1), duration_minutes=60.0,
            ),
            _usage_row(
                2, 'inst-keep', 7, 1, 'compute', 'hourly.billing',
                '3.000000', base + timedelta(hours=2), duration_minutes=None,
            ),
            _usage_row(
                3, 'inst-keep', 7, 1, 'disk', 'hourly.disk_billing',
                '0.500000', base + timedelta(hours=2), duration_minutes=60.0,
            ),
            _usage_row(
                4, 'inst-skip', 7, 1, 'compute', 'hourly.billing',
                '10.000000', base + timedelta(hours=1), duration_minutes=60.0,
            ),
            _usage_row(
                5, 'inst-excl', 7, 1, 'compute', 'hourly.billing',
                '4.000000', base + timedelta(hours=5), duration_minutes=60.0,
            ),
            _usage_row(
                6, 'inst-excl', 7, 1, 'compute', 'hourly.billing',
                '1.250000', base + timedelta(hours=10), duration_minutes=60.0,
            ),
        ]
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(insert(usage), rows)

        async with engine.connect() as conn:
            # invoice_repository.py: get_usage_summary_for_invoice
            q_sum = (
                select(
                    usage.c.instance_id,
                    func.sum(usage.c.cost).label('total_cost'),
                    func.count().label('record_count'),
                    func.min(usage.c.billing_start).label('earliest_billing'),
                    func.max(usage.c.billing_end).label('latest_billing'),
                )
                .where(
                    usage.c.team_id == 7,
                    usage.c.timestamp >= base,
                    usage.c.timestamp < base + timedelta(days=2),
                )
                .group_by(usage.c.instance_id)
                .order_by(literal_column('total_cost').desc())
            )
            s_rows = (await conn.execute(q_sum)).fetchall()
            assert s_rows[0].instance_id == 'inst-skip'

            # invoice_repository.py: get_usage_import_summary_for_invoice
            c_cost = func.sumIf(
                usage.c.cost, usage.c.usage_type != 'disk'
            ).label('compute_cost')
            d_cost = func.sumIf(
                usage.c.cost, usage.c.usage_type == 'disk'
            ).label('disk_cost')
            c_mins = func.sumIf(
                func.ifNull(usage.c.duration_minutes, 0),
                usage.c.usage_type != 'disk',
            ).label('compute_minutes')
            q_imp = (
                select(usage.c.instance_id, c_cost, d_cost, c_mins)
                .where(
                    usage.c.team_id == 7,
                    usage.c.timestamp >= base,
                    usage.c.timestamp < base + timedelta(days=2),
                )
                .group_by(usage.c.instance_id)
                .order_by(
                    (
                        literal_column('compute_cost')
                        + literal_column('disk_cost')
                    ).desc()
                )
            )
            imp = {r.instance_id: r for r in (await conn.execute(q_imp))}
            assert imp['inst-keep'].compute_cost == Decimal('5.000000')
            assert imp['inst-keep'].disk_cost == Decimal('0.500000')
            assert imp['inst-keep'].compute_minutes == pytest.approx(60.0)

            # invoice_repository.py: list_chargeable_metered_usage_for_period
            # Replace dynamic OR window predicates with external tables.
            excluded_windows = [
                (
                    'inst-excl',
                    base + timedelta(hours=4),
                    base + timedelta(hours=6),
                ),
            ]
            # Pad to 500 windows to prove SQL does not grow with window count.
            for i in range(499):
                excluded_windows.append(
                    (
                        f'inst-noise-{i}',
                        base + timedelta(hours=i % 24),
                        base + timedelta(hours=(i % 24) + 1),
                    )
                )
            win_ext = external_table(
                'excluded_windows',
                Column('instance_id', ch_types.String),
                Column('window_start', ch_types.DateTime),
                Column('window_end', ch_types.DateTime),
                data=excluded_windows,
            )
            not_covered = ~exists(
                select(literal(1))
                .select_from(win_ext)
                .where(
                    win_ext.c.instance_id == usage.c.instance_id,
                    usage.c.billing_start >= win_ext.c.window_start,
                    usage.c.billing_start < win_ext.c.window_end,
                )
            )
            q_chargeable_exists = (
                select(
                    usage.c.instance_id,
                    usage.c.instance_type,
                    usage.c.usage_type,
                    func.sum(usage.c.cost).label('total_cost'),
                    func.count().label('rec_count'),
                    func.sum(usage.c.duration_minutes).label('total_minutes'),
                )
                .where(
                    usage.c.team_id == 7,
                    usage.c.billing_start >= base,
                    usage.c.billing_start < base + timedelta(days=2),
                    not_in_external(
                        usage.c.instance_id,
                        ['inst-skip'],
                        name='skip_period_ids',
                    ),
                    not_covered,
                )
                .group_by(
                    usage.c.instance_id,
                    usage.c.instance_type,
                    usage.c.usage_type,
                )
            )
            # Also verify LEFT OUTER JOIN ... IS NULL (portable anti-join).
            q_chargeable_anti = (
                select(
                    usage.c.instance_id,
                    usage.c.usage_type,
                    func.sum(usage.c.cost).label('total_cost'),
                )
                .select_from(
                    usage.outerjoin(
                        win_ext,
                        and_(
                            win_ext.c.instance_id == usage.c.instance_id,
                            usage.c.billing_start >= win_ext.c.window_start,
                            usage.c.billing_start < win_ext.c.window_end,
                        ),
                    )
                )
                .where(
                    usage.c.team_id == 7,
                    usage.c.billing_start >= base,
                    usage.c.billing_start < base + timedelta(days=2),
                    not_in_external(
                        usage.c.instance_id,
                        ['inst-skip'],
                        name='skip_period_ids',
                    ),
                    win_ext.c.instance_id.is_(None),
                )
                .group_by(usage.c.instance_id, usage.c.usage_type)
                .order_by(usage.c.instance_id, usage.c.usage_type)
            )
            # Portable cross-version (CH 22.5 / 23.8 / 26.3):
            # equi-join aggregated external windows + arrayExists(Lambda).
            ew_subq = (
                select(
                    win_ext.c.instance_id,
                    func.groupArray(
                        tuple_(win_ext.c.window_start, win_ext.c.window_end)
                    ).label('wins'),
                )
                .group_by(win_ext.c.instance_id)
                .subquery('ew')
            )
            q_chargeable_portable = (
                select(
                    usage.c.instance_id,
                    usage.c.usage_type,
                    func.sum(usage.c.cost).label('total_cost'),
                )
                .select_from(
                    usage.outerjoin(
                        ew_subq,
                        usage.c.instance_id == ew_subq.c.instance_id,
                    )
                )
                .where(
                    usage.c.team_id == 7,
                    usage.c.billing_start >= base,
                    usage.c.billing_start < base + timedelta(days=2),
                    not_in_external(
                        usage.c.instance_id,
                        ['inst-skip'],
                        name='skip_period_ids',
                    ),
                    ~func.arrayExists(
                        Lambda(
                            lambda w: and_(
                                usage.c.billing_start >= tuple_element(w, 1),
                                usage.c.billing_start < tuple_element(w, 2),
                            )
                        ),
                        ew_subq.c.wins,
                    ),
                )
                .group_by(usage.c.instance_id, usage.c.usage_type)
                .order_by(usage.c.instance_id, usage.c.usage_type)
            )
            portable_sql = str(
                q_chargeable_portable.compile(dialect=engine.dialect)
            )
            # 500 excluded windows stay constant-size SQL (< 2 KB vs ~45 KB).
            assert len(portable_sql) < 2000
            portable_rows = (
                await conn.execute(q_chargeable_portable)
            ).fetchall()
            expected_chargeable = [
                ('inst-excl', 'compute', Decimal('1.250000')),
                ('inst-keep', 'compute', Decimal('5.000000')),
                ('inst-keep', 'disk', Decimal('0.500000')),
            ]
            assert [
                (r.instance_id, r.usage_type, r.total_cost)
                for r in portable_rows
            ] == expected_chargeable

            # Also verify non-equi LEFT OUTER JOIN ... IS NULL and correlated
            # NOT EXISTS on ClickHouse 24+ (22.5/23.8 lack non-equi JOINs).
            if await _server_major_version(conn) >= 24:
                compiled_anti = str(
                    q_chargeable_anti.compile(dialect=engine.dialect)
                )
                assert len(compiled_anti) < 2000
                anti_rows = (await conn.execute(q_chargeable_anti)).fetchall()
                assert [
                    (r.instance_id, r.usage_type, r.total_cost)
                    for r in anti_rows
                ] == expected_chargeable

                ex_rows = (await conn.execute(q_chargeable_exists)).fetchall()
                ex_totals = {
                    (r.instance_id, r.usage_type): r.total_cost
                    for r in ex_rows
                }
                assert ex_totals == {
                    ('inst-excl', 'compute'): Decimal('1.250000'),
                    ('inst-keep', 'compute'): Decimal('5.000000'),
                    ('inst-keep', 'disk'): Decimal('0.500000'),
                }
    finally:
        await _drop(engine, usage_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_instance_events_and_usage_audit():
    ev_name = _table_name('instance_events')
    act_name = _table_name('activity_logs')
    meta = MetaData()
    events = _make_instance_events(ev_name, meta)
    activity = _make_activity_logs(act_name, meta)
    engine = _engine()
    try:
        base = datetime(2026, 3, 10, 10, 0, 0)
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(events),
                [
                    {
                        'instance_id': 'inst-1',
                        'team_id': 5,
                        'event_type': 'instance.create.awaiting',
                        'timestamp': base - timedelta(hours=3),
                        'correlation_id': 'c0',
                        'operation_payload': '{}',
                        'triggered_by': 1,
                    },
                    {
                        'instance_id': 'inst-1',
                        'team_id': 5,
                        'event_type': 'instance.create.end',
                        'timestamp': base - timedelta(hours=2),
                        'correlation_id': 'c1',
                        'operation_payload': '{}',
                        'triggered_by': 1,
                    },
                    {
                        'instance_id': 'inst-1',
                        'team_id': 5,
                        'event_type': 'instance.power_on.end',
                        'timestamp': base - timedelta(hours=1),
                        'correlation_id': 'c2',
                        'operation_payload': '{}',
                        'triggered_by': 1,
                    },
                    {
                        'instance_id': 'inst-1',
                        'team_id': 5,
                        'event_type': 'instance.update.end',
                        'timestamp': base + timedelta(minutes=15),
                        'correlation_id': 'c3',
                        'operation_payload': json.dumps(
                            {'old_disk_size': 20, 'disk_size': 40}
                        ),
                        'triggered_by': 1,
                    },
                    {
                        'instance_id': 'inst-1',
                        'team_id': 5,
                        'event_type': 'instance.power_off.start',
                        'timestamp': base + timedelta(minutes=30),
                        'correlation_id': 'c4',
                        'operation_payload': '{}',
                        'triggered_by': 0,
                    },
                ],
            )
            await conn.execute(
                insert(activity),
                [
                    {
                        'request_date': base.date(),
                        'request_time': base + timedelta(minutes=29),
                        'http_method': 'POST',
                        'request_path': '/api/v1/instances/inst-1/stop',
                        'response_code': 200,
                    },
                    {
                        'request_date': base.date(),
                        'request_time': base + timedelta(minutes=35),
                        'http_method': 'DELETE',
                        'request_path': '/api/v1/instances/inst-2',
                        'response_code': 204,
                    },
                    {
                        'request_date': base.date(),
                        'request_time': base + timedelta(minutes=40),
                        'http_method': 'POST',
                        'request_path': '/api/v1/instances/inst-3/shutdown',
                        'response_code': 500,
                    },
                ],
            )

        async with engine.connect() as conn:
            # billing_query_repository.py: get_power_on_boundaries
            inst_ext = external_table(
                'scope_inst_ids',
                Column('inst_id', ch_types.String),
                data=['inst-1'],
            )
            accepted = (
                select(
                    events.c.instance_id,
                    events.c.team_id,
                    func.min(events.c.timestamp).label('accepted_at'),
                )
                .where(
                    events.c.instance_id.in_(select(inst_ext.c.inst_id)),
                    events.c.event_type == 'instance.create.awaiting',
                )
                .group_by(events.c.instance_id, events.c.team_id)
                .cte('accepted')
            )
            powered = (
                select(
                    events.c.instance_id,
                    events.c.team_id,
                    events.c.timestamp,
                )
                .where(
                    events.c.instance_id.in_(select(inst_ext.c.inst_id)),
                    events.c.event_type == 'instance.power_on.end',
                )
                .subquery('powered')
            )
            q_pow = (
                select(
                    accepted.c.instance_id,
                    accepted.c.team_id,
                    func.minOrNullIf(
                        powered.c.timestamp,
                        powered.c.timestamp > accepted.c.accepted_at,
                    ).label('first_power_on_at'),
                )
                .select_from(
                    accepted.outerjoin(
                        powered,
                        and_(
                            accepted.c.instance_id == powered.c.instance_id,
                            accepted.c.team_id == powered.c.team_id,
                        ),
                    )
                )
                .group_by(accepted.c.instance_id, accepted.c.team_id)
            )
            pow_rows = (await conn.execute(q_pow)).fetchall()
            assert len(pow_rows) == 1
            assert pow_rows[0].first_power_on_at == base - timedelta(hours=1)

            # record_instance_usage.py: _query_window_entry_states
            q_entry = (
                select(
                    events.c.instance_id,
                    func.argMax(
                        events.c.event_type,
                        tuple_(
                            events.c.timestamp,
                            events.c.event_type.notin_([
                                'instance.create.end',
                                'instance.power_on.end',
                            ]),
                            func.endsWith(events.c.event_type, '.end'),
                            events.c.event_type,
                        ),
                    ).label('last_event'),
                    func.max(events.c.timestamp).label('last_time'),
                )
                .where(
                    in_external(
                        events.c.instance_id, ['inst-1'], name='entry_inst'
                    ),
                    events.c.timestamp < base,
                    in_external(
                        events.c.event_type,
                        [
                            'instance.create.end',
                            'instance.power_on.end',
                            'instance.power_off.start',
                        ],
                        name='entry_types',
                    ),
                )
                .group_by(events.c.instance_id)
            )
            entry_rows = (await conn.execute(q_entry)).fetchall()
            assert entry_rows[0].last_event == 'instance.power_on.end'

            # record_instance_usage.py: record_instance_usage
            q_rec = (
                select(
                    events.c.instance_id,
                    events.c.event_type,
                    events.c.timestamp,
                    events.c.team_id,
                    events.c.correlation_id,
                    func.if_(
                        events.c.event_type == 'instance.update.end',
                        func.JSONExtractUInt(
                            events.c.operation_payload, 'old_disk_size'
                        ),
                        0,
                    ).label('old_gb'),
                    func.if_(
                        events.c.event_type == 'instance.update.end',
                        func.JSONExtractUInt(
                            events.c.operation_payload, 'disk_size'
                        ),
                        0,
                    ).label('new_gb'),
                )
                .where(
                    in_external(
                        events.c.instance_id, ['inst-1'], name='rec_inst'
                    ),
                    events.c.timestamp >= base,
                    or_(
                        and_(
                            events.c.timestamp <= base + timedelta(hours=1),
                            in_external(
                                events.c.event_type,
                                ['instance.power_off.start'],
                                name='rec_types',
                            ),
                        ),
                        and_(
                            bindparam('include_storage') == 1,
                            events.c.event_type == 'instance.update.end',
                        ),
                    ),
                )
                .order_by(events.c.timestamp.asc())
            )
            rec_rows = (
                await conn.execute(q_rec, {'include_storage': 1})
            ).fetchall()
            assert rec_rows[0].old_gb == 20
            assert rec_rows[0].new_gb == 40
            assert rec_rows[1].event_type == 'instance.power_off.start'

            # usage_audit_repository.py: get_instance_events
            q_audit_ev = (
                select(
                    events.c.instance_id,
                    events.c.event_type,
                    events.c.timestamp,
                )
                .where(
                    in_external(
                        events.c.instance_id, ['inst-1'], name='audit_inst'
                    ),
                    in_external(
                        events.c.event_type,
                        ['instance.power_on.end', 'instance.power_off.start'],
                        name='audit_types',
                    ),
                )
                .order_by(events.c.instance_id, events.c.timestamp)
            )
            assert len((await conn.execute(q_audit_ev)).fetchall()) == 2

            # usage_audit_repository.py: get_system_stop_times
            q_sys_stop = (
                select(
                    events.c.instance_id,
                    events.c.event_type,
                    events.c.timestamp,
                )
                .where(
                    in_external(
                        events.c.instance_id, ['inst-1'], name='stop_inst'
                    ),
                    events.c.triggered_by == 0,
                    events.c.event_type.in_([
                        'instance.power_off.start',
                        'instance.shutdown.start',
                        'instance.delete.start',
                    ]),
                    func.toDate(events.c.timestamp).between(
                        base.date(), base.date()
                    ),
                )
                .order_by(events.c.timestamp)
            )
            assert len((await conn.execute(q_sys_stop)).fetchall()) == 1

            # usage_audit_repository.py: get_api_stop_times
            q_api_stop = (
                select(
                    activity.c.request_path,
                    activity.c.http_method,
                    activity.c.request_time,
                )
                .where(
                    activity.c.request_date.between(base.date(), base.date()),
                    activity.c.response_code < 300,
                    or_(
                        and_(
                            activity.c.http_method == 'POST',
                            or_(
                                activity.c.request_path.like(
                                    '/api/v1/instances/%/stop'
                                ),
                                activity.c.request_path.like(
                                    '/api/v1/instances/%/shutdown'
                                ),
                            ),
                        ),
                        and_(
                            activity.c.http_method == 'DELETE',
                            activity.c.request_path.like(
                                '/api/v1/instances/%'
                            ),
                        ),
                    ),
                )
                .order_by(activity.c.request_time)
            )
            api_rows = (await conn.execute(q_api_stop)).fetchall()
            assert [r.http_method for r in api_rows] == ['POST', 'DELETE']

            # usage_audit_repository.py: get_instance_events_with_triggered_by
            q_trig = (
                select(
                    events.c.instance_id,
                    events.c.event_type,
                    events.c.timestamp,
                    events.c.triggered_by,
                )
                .where(
                    in_external(
                        events.c.instance_id, ['inst-1'], name='trig_inst'
                    ),
                    func.toDate(events.c.timestamp).between(
                        base.date(), base.date()
                    ),
                )
                .order_by(events.c.timestamp)
            )
            assert len((await conn.execute(q_trig)).fetchall()) == 5
    finally:
        await _drop(engine, ev_name)
        await _drop(engine, act_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_payment_webhooks_and_admission_resets():
    wh_name = _table_name('payment_webhooks')
    rst_name = _table_name('admission_resets')
    meta = MetaData()
    wh = _make_payment_webhooks(wh_name, meta)
    rst = _make_admission_resets(rst_name, meta)
    engine = _engine()
    try:
        base = _now_naive() - timedelta(hours=2)
        base_utc = base.replace(tzinfo=timezone.utc)
        reset_uuid = str(uuid.uuid4())
        reset_uuid_2 = str(uuid.uuid4())
        failed_payload = json.dumps({
            'created': int(base_utc.timestamp()),
            'data': {
                'object': {
                    'id': 'ch_fail_1',
                    'customer': 'cus_1001',
                    'created': int(
                        (base_utc + timedelta(minutes=10)).timestamp()
                    ),
                    'payment_method': 'pm_1',
                    'outcome': {
                        'type': 'blocked',
                        'reason': 'highest_risk_level',
                    },
                    'metadata': {
                        'env': 'prod',
                        'source': 'user_topup',
                        'team_id': '42',
                        'order_id': 'ord_1',
                    },
                }
            },
        })
        failed_payload_2 = json.dumps({
            'created': int(base_utc.timestamp()) + 10,
            'data': {
                'object': {
                    'id': 'ch_fail_2',
                    'customer': 'cus_1002',
                    'created': int(
                        (base_utc + timedelta(minutes=20)).timestamp()
                    ),
                    'payment_method': 'pm_2',
                    'outcome': {
                        'type': 'blocked',
                        'reason': 'highest_risk_level',
                    },
                    'metadata': {
                        'env': 'prod',
                        'source': 'user_topup',
                        'team_id': '42',
                        'order_id': 'ord_2',
                    },
                }
            },
        })
        crypto_payload = json.dumps({
            'created': int(base_utc.timestamp()) + 20,
            'data': {
                'object': {
                    'id': 'ch_ok_1',
                    'customer': 'cus_1001',
                    'payment_intent': 'pi_1',
                    'payment_method_details': {
                        'type': 'crypto',
                        'crypto': {'buyer_address': '0xabc123'},
                    },
                    'metadata': {
                        'env': 'prod',
                        'source': 'user_topup',
                        'team_id': '42',
                    },
                }
            },
        })
        dispute_payload = json.dumps({
            'created': int(base_utc.timestamp()) + 30,
            'data': {
                'object': {
                    'id': 'dp_1',
                    'charge': 'ch_ok_1',
                    'payment_intent': 'pi_1',
                    'amount': 5000,
                    'currency': 'usd',
                    'status': 'needs_response',
                }
            },
        })
        pi_payload = json.dumps({
            'created': int(base_utc.timestamp()) + 5,
            'data': {'object': {'id': 'pi_1'}},
        })

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(wh),
                [
                    {
                        'snowflake_id': 1,
                        'id': 'evt_1',
                        'type': 'charge.failed',
                        'created_at': base + timedelta(minutes=10),
                        'payload': failed_payload,
                        'related_user_id': 100,
                        'actor_user_id': 100,
                    },
                    {
                        'snowflake_id': 2,
                        'id': 'evt_2',
                        'type': 'charge.failed',
                        'created_at': base + timedelta(minutes=20),
                        'payload': failed_payload_2,
                        'related_user_id': 100,
                        'actor_user_id': 100,
                    },
                    {
                        'snowflake_id': 3,
                        'id': 'evt_3',
                        'type': 'charge.succeeded',
                        'created_at': base + timedelta(minutes=25),
                        'payload': crypto_payload,
                        'related_user_id': 100,
                        'actor_user_id': 100,
                    },
                    {
                        'snowflake_id': 4,
                        'id': 'evt_4',
                        'type': 'charge.dispute.created',
                        'created_at': base + timedelta(minutes=30),
                        'payload': dispute_payload,
                        'related_user_id': 100,
                        'actor_user_id': 100,
                    },
                    {
                        'snowflake_id': 5,
                        'id': 'evt_5',
                        'type': 'payment_intent.created',
                        'created_at': base + timedelta(minutes=5),
                        'payload': pi_payload,
                        'related_user_id': 100,
                        'actor_user_id': 100,
                    },
                    {
                        'snowflake_id': 6,
                        'id': 'evt_6',
                        'type': 'charge.failed',
                        'created_at': base + timedelta(minutes=40),
                        'payload': failed_payload,
                        'related_user_id': 100,
                        'actor_user_id': None,
                    },
                ],
            )
            # payment_admission_reset_repository.py: insert
            await conn.execute(
                insert(rst).values(
                    actor_user_id=bindparam('actor_user_id'),
                    reset_id=bindparam('reset_id'),
                    reset_by=bindparam('reset_by'),
                    reason=bindparam('reason'),
                    reset_at=bindparam('reset_at'),
                ),
                [
                    {
                        'actor_user_id': 100,
                        'reset_id': reset_uuid,
                        'reset_by': 900,
                        'reason': 'manual review',
                        'reset_at': base + timedelta(minutes=15),
                    },
                    {
                        'actor_user_id': 100,
                        'reset_id': reset_uuid,
                        'reset_by': 901,
                        'reason': 'duplicate insert',
                        'reset_at': base + timedelta(minutes=16),
                    },
                    {
                        'actor_user_id': 100,
                        'reset_id': reset_uuid_2,
                        'reset_by': 900,
                        'reason': 'follow-up',
                        'reset_at': base + timedelta(minutes=1),
                    },
                ],
            )

        async with engine.connect() as conn:
            # workspace billing webhook handler: async_insert + server fn
            id_fn = await _snowflake_expr(conn)
            q_wh_ins = insert(wh).values(
                snowflake_id=id_fn,
                id=bindparam('id'),
                type=bindparam('type'),
                created_at=bindparam('created_at'),
                payload=bindparam('payload'),
                related_user_id=bindparam('related_user_id'),
                actor_user_id=bindparam('actor_user_id'),
            )
            await conn.execute(
                q_wh_ins,
                {
                    'id': 'evt_fn_ins',
                    'type': 'charge.succeeded',
                    'created_at': base + timedelta(minutes=50),
                    'payload': '{}',
                    'related_user_id': 101,
                    'actor_user_id': 101,
                },
                execution_options={
                    'settings': {
                        'async_insert': 1,
                        'wait_for_async_insert': 1,
                    }
                },
            )

            # api/routes/admin/workspaces/extra.py:
            # Replace LIKE OR predicates with Lambda + arrayExists + ext table.
            cus_ext = external_table(
                'customer_ids',
                Column('cid', ch_types.String),
                data=['cus_1001', 'cus_1002'],
            )
            cus_arr = select(func.groupArray(cus_ext.c.cid)).scalar_subquery()
            q_wh_like = (
                select(
                    wh.c.snowflake_id,
                    wh.c.id,
                    wh.c.type,
                    wh.c.created_at,
                    wh.c.payload,
                )
                .where(
                    func.arrayExists(
                        Lambda(lambda c: func.position(wh.c.payload, c) > 0),
                        cus_arr,
                    ),
                    wh.c.type == bindparam('ev_type'),
                    wh.c.created_at >= bindparam('since'),
                )
                .order_by(wh.c.created_at.desc())
                .limit(bindparam('lim'))
            )
            like_rows = (
                await conn.execute(
                    q_wh_like,
                    {'ev_type': 'charge.failed', 'since': base, 'lim': 10},
                )
            ).fetchall()
            assert len(like_rows) == 3

            # risk_block_reader.py: _FLOOR_QUERY
            floor_inner = (
                select(
                    rst.c.reset_id,
                    func.min(rst.c.reset_at).label('min_reset_at'),
                )
                .where(rst.c.actor_user_id == bindparam('actor_user_id'))
                .group_by(rst.c.reset_id)
                .subquery('rf')
            )
            q_floor = select(func.max(floor_inner.c.min_reset_at))
            floor_at = (
                await conn.execute(q_floor, {'actor_user_id': 100})
            ).scalar()
            assert floor_at == base + timedelta(minutes=15)

            # signal_loss_alert.py: _LANDED_QUERY shape
            q_landed = select(
                func.count().label('landed'),
                func.countIf(wh.c.actor_user_id.is_(None)).label(
                    'landed_null_actor'
                ),
            ).where(
                wh.c.created_at >= base,
                wh.c.created_at < base + timedelta(hours=1),
                wh.c.type == 'charge.failed',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'metadata', 'env'
                ) == 'prod',
            )
            landed_row = (await conn.execute(q_landed)).one()
            assert landed_row.landed == 3
            assert landed_row.landed_null_actor == 1

            # crypto_alert_clickhouse_repository.py: previous_wallets
            wallet_expr = func.JSONExtractString(
                wh.c.payload, 'data', 'object',
                'payment_method_details', 'crypto', 'buyer_address',
            ).label('wallet')
            q_wallets = (
                select(wallet_expr)
                .distinct()
                .where(
                    wh.c.type == 'charge.succeeded',
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object',
                        'payment_method_details', 'type',
                    ) == 'crypto',
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'metadata', 'env'
                    ) == 'prod',
                    or_(
                        func.JSONExtractString(
                            wh.c.payload, 'data', 'object',
                            'metadata', 'team_id',
                        ).in_(['42', 'hash42']),
                        func.JSONExtractString(
                            wh.c.payload, 'data', 'object',
                            'metadata', 'team_id_hashid',
                        ) == 'hash42',
                    ),
                    literal_column('wallet') != '',
                )
                .order_by(literal_column('wallet'))
            )
            assert (await conn.execute(q_wallets)).scalars().all() == [
                '0xabc123'
            ]

            # payment_admission_reset_repository.py: find_by_reset_id
            q_find_rst = (
                select(
                    rst.c.actor_user_id,
                    rst.c.reset_id,
                    func.argMin(rst.c.reset_by, rst.c.reset_at).label(
                        'min_reset_by'
                    ),
                    func.argMin(rst.c.reason, rst.c.reset_at).label(
                        'min_reason'
                    ),
                    func.min(rst.c.reset_at).label('min_reset_at'),
                )
                .where(rst.c.reset_id == reset_uuid)
                .group_by(rst.c.actor_user_id, rst.c.reset_id)
            )
            fr = (await conn.execute(q_find_rst)).one()
            assert fr.min_reset_by == 900
            assert fr.min_reason == 'manual review'

            # payment_admission_reset_repository.py: list_recent
            q_recent_one = (
                select(
                    rst.c.actor_user_id,
                    rst.c.reset_id,
                    func.argMin(rst.c.reset_by, rst.c.reset_at).label(
                        'min_reset_by'
                    ),
                    func.argMin(rst.c.reason, rst.c.reset_at).label(
                        'min_reason'
                    ),
                    func.min(rst.c.reset_at).label('min_reset_at'),
                )
                .where(rst.c.actor_user_id == 100)
                .group_by(rst.c.actor_user_id, rst.c.reset_id)
                .order_by(literal_column('min_reset_at').desc())
                .limit(20)
            )
            assert len((await conn.execute(q_recent_one)).fetchall()) == 2

            # webhook_log_clickhouse_repository.py: dispute_events
            q_disp = (
                select(wh.c.id, wh.c.type, wh.c.created_at)
                .where(
                    wh.c.created_at >= base,
                    func.startsWith(wh.c.type, 'charge.dispute.'),
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'id'
                    ) == 'dp_1',
                )
                .order_by(wh.c.created_at, wh.c.id)
            )
            assert [r.id for r in (await conn.execute(q_disp))] == ['evt_4']

            # webhook_log_clickhouse_repository.py: payment_intent_events
            q_pi = (
                select(wh.c.payload)
                .where(
                    wh.c.created_at >= base,
                    in_external(
                        wh.c.type,
                        ['payment_intent.created', 'charge.succeeded'],
                        name='pi_ev_types',
                    ),
                    or_(
                        and_(
                            func.startsWith(wh.c.type, 'payment_intent.'),
                            func.JSONExtractString(
                                wh.c.payload, 'data', 'object', 'id'
                            ) == 'pi_1',
                        ),
                        and_(
                            or_(
                                wh.c.type == 'charge.succeeded',
                                func.startsWith(wh.c.type, 'refund.'),
                            ),
                            func.JSONExtractString(
                                wh.c.payload, 'data', 'object',
                                'payment_intent',
                            ) == 'pi_1',
                        ),
                    ),
                )
                .order_by(
                    func.JSONExtractInt(wh.c.payload, 'created'),
                    wh.c.created_at,
                    wh.c.id,
                )
                .limit_by([wh.c.id], limit=1)
            )
            assert len((await conn.execute(q_pi)).fetchall()) == 2

            # payment_admission_console_clickhouse_repository.py:
            # 1) risk_snapshot (floors + blocks)
            rst_inner = (
                select(
                    rst.c.actor_user_id,
                    rst.c.reset_id,
                    func.min(rst.c.reset_at).label('reset_at'),
                )
                .where(
                    in_external(
                        rst.c.actor_user_id, [100], name='snap_rst_actors'
                    )
                )
                .group_by(rst.c.actor_user_id, rst.c.reset_id)
                .subquery('rst_inner')
            )
            q_snap_floors = (
                select(
                    rst_inner.c.actor_user_id,
                    func.max(rst_inner.c.reset_at).label('reset_floor'),
                )
                .group_by(rst_inner.c.actor_user_id)
                .settings(max_execution_time=10)
            )
            assert len((await conn.execute(q_snap_floors)).fetchall()) == 1

            team_match = or_(
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'metadata', 'team_id'
                ) == '42',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'metadata', 'team_id'
                ) == 'hash42',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'metadata', 'team_id_raw'
                ) == '42',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object',
                    'metadata', 'team_id_hashid',
                ) == 'hash42',
            )
            blocked_pred = and_(
                wh.c.type == 'charge.failed',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'outcome', 'type'
                ) == 'blocked',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'outcome', 'reason'
                ) == 'highest_risk_level',
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'metadata', 'env'
                ) == 'prod',
            )
            q_snap_blocks = (
                select(
                    wh.c.actor_user_id,
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'id'
                    ).label('charge_id'),
                    func.JSONExtractUInt(
                        wh.c.payload, 'data', 'object', 'created'
                    ).label('created_epoch'),
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'payment_method'
                    ).label('payment_method_id'),
                )
                .where(
                    wh.c.actor_user_id.is_not(None),
                    wh.c.created_at >= base,
                    blocked_pred,
                    team_match,
                    in_external(
                        wh.c.actor_user_id, [100], name='snap_blk_actors'
                    ),
                )
                .settings(max_execution_time=10)
            )
            assert len((await conn.execute(q_snap_blocks)).fetchall()) == 2

            # 2) reset_count
            rst_all_inner = (
                select(
                    rst.c.actor_user_id,
                    rst.c.reset_id,
                    func.min(rst.c.reset_at).label('reset_at'),
                )
                .group_by(rst.c.actor_user_id, rst.c.reset_id)
                .having(
                    and_(
                        literal_column('reset_at') >= base,
                        literal_column('reset_at') < base + timedelta(hours=1),
                    )
                )
                .subquery('rst_all')
            )
            q_rst_cnt = select(func.count().label('reset_count')).select_from(
                rst_all_inner
            )
            assert (await conn.execute(q_rst_cnt)).scalar() == 2

            # 3) actor_candidate_ids (state='all')
            q_all_risk = (
                select(wh.c.actor_user_id)
                .where(
                    wh.c.actor_user_id.is_not(None),
                    wh.c.created_at >= base,
                    wh.c.created_at < base + timedelta(hours=1),
                    blocked_pred,
                    wh.c.actor_user_id > 0,
                )
                .group_by(wh.c.actor_user_id)
                .order_by(wh.c.actor_user_id)
                .limit(10)
            )
            q_all_rst = (
                select(rst_all_inner.c.actor_user_id)
                .where(rst_all_inner.c.actor_user_id > 0)
                .group_by(rst_all_inner.c.actor_user_id)
                .order_by(rst_all_inner.c.actor_user_id)
                .limit(10)
            )
            assert (await conn.execute(q_all_risk)).scalars().all() == [100]
            assert (await conn.execute(q_all_rst)).scalars().all() == [100]

            # 4) actor_candidate_ids (state='flagged' / 'restricted': 3 CTEs)
            rst_floors_cte = (
                select(
                    rst_all_inner.c.actor_user_id,
                    func.max(rst_all_inner.c.reset_at).label('reset_floor'),
                )
                .group_by(rst_all_inner.c.actor_user_id)
                .cte('reset_floors')
            )
            blk_charges_cte = (
                select(
                    wh.c.actor_user_id,
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'id'
                    ).label('charge_id'),
                    func.max(
                        func.JSONExtractUInt(
                            wh.c.payload, 'data', 'object', 'created'
                        )
                    ).label('created_epoch'),
                )
                .where(
                    wh.c.actor_user_id.is_not(None),
                    wh.c.created_at >= base,
                    wh.c.created_at < base + timedelta(hours=1),
                    blocked_pred,
                )
                .group_by(wh.c.actor_user_id, literal_column('charge_id'))
                .cte('blocked_charges')
            )
            win_epoch = int(base_utc.timestamp())
            now_epoch = int((base_utc + timedelta(hours=1)).timestamp())
            counted_cte = (
                select(blk_charges_cte.c.actor_user_id)
                .select_from(
                    blk_charges_cte.outerjoin(
                        rst_floors_cte,
                        blk_charges_cte.c.actor_user_id
                        == rst_floors_cte.c.actor_user_id,
                    )
                )
                .where(
                    blk_charges_cte.c.created_epoch
                    >= func.greatest(
                        win_epoch,
                        func.ifNull(
                            func.toUnixTimestamp(rst_floors_cte.c.reset_floor),
                            win_epoch,
                        ),
                    ),
                    blk_charges_cte.c.created_epoch < now_epoch,
                )
                .group_by(blk_charges_cte.c.actor_user_id)
                .having(func.count() >= 1)
                .cte('counted_actors')
            )
            q_flagged = (
                select(counted_cte.c.actor_user_id)
                .order_by(counted_cte.c.actor_user_id)
                .limit(10)
            )
            assert (await conn.execute(q_flagged)).scalars().all() == [100]

            # 5) recent_resets (argMin + LIMIT :limit BY actor_user_id)
            q_rec_rst = (
                select(
                    rst.c.actor_user_id,
                    rst.c.reset_id,
                    func.argMin(rst.c.reset_by, rst.c.reset_at).label(
                        'min_reset_by'
                    ),
                    func.argMin(rst.c.reason, rst.c.reset_at).label(
                        'min_reason'
                    ),
                    func.min(rst.c.reset_at).label('min_reset_at'),
                )
                .where(
                    in_external(rst.c.actor_user_id, [100], name='rr_actors')
                )
                .group_by(rst.c.actor_user_id, rst.c.reset_id)
                .order_by(
                    rst.c.actor_user_id,
                    literal_column('min_reset_at').desc(),
                )
                .limit_by([rst.c.actor_user_id], limit=bindparam('lim'))
                .settings(max_execution_time=10)
            )
            rr = (await conn.execute(q_rec_rst, {'lim': 1})).fetchall()
            assert len(rr) == 1
            assert rr[0].reset_id == reset_uuid

            # 6) workspace_reset_events (concat + CAST(NULL) + keyset cursor)
            rst_ev_inner = (
                select(
                    rst.c.actor_user_id,
                    rst.c.reset_id,
                    func.argMin(rst.c.reset_by, rst.c.reset_at).label(
                        'reset_by'
                    ),
                    func.argMin(rst.c.reason, rst.c.reset_at).label('reason'),
                    func.min(rst.c.reset_at).label('event_at'),
                )
                .where(
                    in_external(rst.c.actor_user_id, [100], name='wse_actors')
                )
                .group_by(rst.c.actor_user_id, rst.c.reset_id)
                .subquery('wse_inner')
            )
            ev_id_expr = func.concat(
                'reset:',
                func.toString(rst_ev_inner.c.reset_id),
                ':',
                func.toString(rst_ev_inner.c.actor_user_id),
            )
            null_str = cast(null(), ch_types.Nullable(ch_types.String))
            q_ws_rst = (
                select(
                    ev_id_expr.label('event_id'),
                    rst_ev_inner.c.event_at,
                    literal('payment_admission_reset').label('kind'),
                    rst_ev_inner.c.actor_user_id,
                    null_str.label('payment_method_id'),
                    rst_ev_inner.c.reason,
                    rst_ev_inner.c.reset_by.label('admin_user_id'),
                )
                .where(
                    rst_ev_inner.c.event_at >= base,
                    rst_ev_inner.c.event_at < base + timedelta(hours=1),
                    or_(
                        rst_ev_inner.c.event_at < base + timedelta(minutes=20),
                        and_(
                            rst_ev_inner.c.event_at
                            == base + timedelta(minutes=20),
                            ev_id_expr < 'reset:zzz',
                        ),
                    ),
                )
                .order_by(
                    rst_ev_inner.c.event_at.desc(),
                    literal_column('event_id').desc(),
                )
                .limit(10)
            )
            assert len((await conn.execute(q_ws_rst)).fetchall()) == 2

            # 7) workspace_payment_actor_ids
            q_ws_actors = (
                select(wh.c.actor_user_id)
                .distinct()
                .where(
                    wh.c.actor_user_id.is_not(None),
                    wh.c.created_at >= base,
                    wh.c.created_at < base + timedelta(hours=1),
                    in_external(
                        wh.c.type,
                        ['charge.succeeded', 'charge.failed'],
                        name='ws_charge_types',
                    ),
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'metadata', 'env'
                    ) == 'prod',
                    team_match,
                )
            )
            assert (await conn.execute(q_ws_actors)).scalars().all() == [100]

            # 8) workspace_payment_events (CTE + if(startsWith) + JSONHas)
            ws_charge_pred = and_(
                in_external(
                    wh.c.type,
                    ['charge.succeeded', 'charge.failed'],
                    name='ev_charge_types',
                ),
                func.JSONExtractString(
                    wh.c.payload, 'data', 'object', 'metadata', 'env'
                ) == 'prod',
                team_match,
            )
            ws_charges_cte = (
                select(
                    func.JSONExtractString(
                        wh.c.payload, 'data', 'object', 'id'
                    ).label('charge_id')
                )
                .where(
                    ws_charge_pred,
                    wh.c.created_at < base + timedelta(hours=1),
                )
                .cte('ws_charge_ids')
            )
            is_dispute = func.startsWith(wh.c.type, 'charge.dispute.')
            q_ws_ev = (
                select(
                    func.concat('gw:', wh.c.id).label('event_id'),
                    wh.c.created_at.label('event_at'),
                    wh.c.type.label('kind'),
                    wh.c.actor_user_id,
                    func.if_(
                        and_(
                            is_dispute,
                            func.JSONHas(
                                wh.c.payload, 'data', 'object', 'amount'
                            ),
                        ),
                        func.JSONExtractInt(
                            wh.c.payload, 'data', 'object', 'amount'
                        ),
                        null(),
                    ).label('amount'),
                    func.if_(
                        is_dispute,
                        func.JSONExtractString(
                            wh.c.payload, 'data', 'object', 'currency'
                        ),
                        '',
                    ).label('currency'),
                )
                .where(
                    wh.c.created_at >= base,
                    wh.c.created_at < base + timedelta(hours=1),
                    or_(
                        ws_charge_pred,
                        and_(
                            in_external(
                                wh.c.type,
                                ['charge.dispute.created'],
                                name='ws_sec_types',
                            ),
                            or_(
                                in_external(
                                    func.JSONExtractString(
                                        wh.c.payload, 'data', 'object',
                                        'payment_intent',
                                    ),
                                    ['pi_1'],
                                    name='ws_pi_ids',
                                    type_=ch_types.String,
                                ),
                                func.JSONExtractString(
                                    wh.c.payload, 'data', 'object', 'charge'
                                ).in_(select(ws_charges_cte.c.charge_id)),
                            ),
                        ),
                    ),
                )
                .order_by(
                    literal_column('event_at').desc(),
                    literal_column('event_id').desc(),
                )
                .limit(20)
                .settings(max_execution_time=10)
            )
            ws_rows = (await conn.execute(q_ws_ev)).fetchall()
            assert any(r.amount == 5000 for r in ws_rows)
    finally:
        await _drop(engine, wh_name)
        await _drop(engine, rst_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_recharge_events_logging():
    tbl_name = _table_name('recharge_events')
    meta = MetaData()
    tbl = _make_recharge_events(tbl_name, meta)
    sys_tables = Table(
        'tables',
        MetaData(),
        Column('database', ch_types.String),
        Column('name', ch_types.String),
        schema='system',
    )
    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)

        async with engine.connect() as conn:
            q_exists = (
                select(func.count())
                .select_from(sys_tables)
                .where(
                    sys_tables.c.database == func.currentDatabase(),
                    sys_tables.c.name == bindparam('tbl_name'),
                )
            )
            assert (
                await conn.execute(q_exists, {'tbl_name': tbl_name})
            ).scalar_one() == 1

            ev_id = str(uuid.uuid4())
            ts = datetime.now(timezone.utc)
            id_fn = await _snowflake_expr(conn)
            q_ins = insert(tbl).values(
                snowflake_id=id_fn,
                event_id=bindparam('event_id'),
                transaction_id=bindparam('transaction_id'),
                timestamp=bindparam('timestamp'),
                user_id=bindparam('user_id'),
                current_credits=bindparam('current_credits'),
                target_credits=bindparam('target_credits'),
                transfer_amount=bindparam('transfer_amount'),
                user_balance_before=bindparam('user_balance_before'),
                user_balance_after=bindparam('user_balance_after'),
            )
            await conn.execute(
                q_ins,
                {
                    'event_id': ev_id,
                    'transaction_id': 'tx-1',
                    'timestamp': ts,
                    'user_id': 77,
                    'current_credits': 1.0,
                    'target_credits': 10.0,
                    'transfer_amount': 9.0,
                    'user_balance_before': 50.0,
                    'user_balance_after': 41.0,
                },
            )

            q_verify = select(func.count()).select_from(tbl).where(
                tbl.c.event_id == bindparam('event_id')
            )
            assert (
                await conn.execute(q_verify, {'event_id': ev_id})
            ).scalar_one() == 1
    finally:
        await _drop(engine, tbl_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_spend_logs_all_eleven_queries():
    tbl_name = _table_name('api_spend_logs')
    meta = MetaData()
    tbl = _make_api_spend_logs(tbl_name, meta)
    engine = _engine()
    try:
        base = datetime(2026, 3, 16, 12, 0, 0, tzinfo=timezone.utc)
        rows = [
            {
                'request_id': 'req-1',
                'user_id': 1,
                'key_id': 10,
                'timestamp': base,
                'model': 'model-a',
                'provider': 'prov-1',
                'endpoint': '/v1/chat',
                'input_tokens': 100,
                'output_tokens': 50,
                'cache_read_input_tokens': 10,
                'cache_creation_input_tokens': 5,
                'image_count': 0,
                'audio_seconds': 0.0,
                'total_cost': Decimal('1.500000'),
                'input_cost': Decimal('1.000000'),
                'output_cost': Decimal('0.500000'),
            },
            {
                'request_id': 'req-2',
                'user_id': 1,
                'key_id': 10,
                'timestamp': base + timedelta(seconds=30),
                'model': 'model-a',
                'provider': 'prov-1',
                'endpoint': '/v1/chat',
                'input_tokens': 200,
                'output_tokens': 100,
                'cache_read_input_tokens': 0,
                'cache_creation_input_tokens': 0,
                'image_count': 1,
                'audio_seconds': 2.5,
                'total_cost': Decimal('2.500000'),
                'input_cost': Decimal('1.500000'),
                'output_cost': Decimal('1.000000'),
            },
            {
                'request_id': 'req-3',
                'user_id': 2,
                'key_id': 20,
                'timestamp': base + timedelta(minutes=5),
                'model': 'model-b',
                'provider': 'prov-2',
                'endpoint': '/v1/embed',
                'input_tokens': 50,
                'output_tokens': 0,
                'cache_read_input_tokens': 0,
                'cache_creation_input_tokens': 0,
                'image_count': 0,
                'audio_seconds': 0.0,
                'total_cost': Decimal('0.250000'),
                'input_cost': Decimal('0.250000'),
                'output_cost': Decimal('0.000000'),
            },
        ]
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(insert(tbl), rows)

        q_settings = {
            'max_execution_time': 30,
            'prefer_column_name_to_alias': 1,
        }
        exp_settings = {
            'max_execution_time': 20,
            'prefer_column_name_to_alias': 1,
            'max_threads': 2,
            'max_memory_usage': 1073741824,
            'log_comment': 'usage_export',
        }
        start_dt64 = func.toDateTime64(bindparam('start_ts'), 3, 'UTC')
        end_dt64 = func.toDateTime64(bindparam('end_ts'), 3, 'UTC')
        params_range = {
            'start_ts': '2026-03-16 00:00:00.000',
            'end_ts': '2026-03-17 00:00:00.000',
        }

        async with engine.connect() as conn:
            # 1. daily
            day_str = func.toString(
                func.toDate(tbl.c.timestamp, 'UTC')
            ).label('date')
            q_daily = (
                select(
                    day_str,
                    tbl.c.model,
                    func.count().label('total_requests'),
                    func.sum(tbl.c.input_tokens + tbl.c.output_tokens).label(
                        'total_tokens'
                    ),
                    func.sum(tbl.c.input_tokens).label('input_tokens'),
                    func.sum(tbl.c.cache_read_input_tokens).label(
                        'cache_read_input_tokens'
                    ),
                    func.sum(tbl.c.cache_creation_input_tokens).label(
                        'cache_creation_input_tokens'
                    ),
                    func.sum(tbl.c.output_tokens).label('output_tokens'),
                    func.sum(tbl.c.image_count).label('image_count'),
                    func.sum(tbl.c.audio_seconds).label('audio_seconds'),
                    func.toString(func.sum(tbl.c.total_cost)).label(
                        'total_cost'
                    ),
                    func.toString(func.sum(tbl.c.input_cost)).label(
                        'input_cost'
                    ),
                    func.toString(func.sum(tbl.c.output_cost)).label(
                        'output_cost'
                    ),
                )
                .where(
                    in_external(tbl.c.key_id, [10], name='daily_keys'),
                    in_external(tbl.c.model, ['model-a'], name='daily_models'),
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .group_by(literal_column('date'), tbl.c.model)
                .order_by(literal_column('date'), tbl.c.model)
                .settings(**q_settings)
            )
            d_rows = (await conn.execute(q_daily, params_range)).fetchall()
            assert len(d_rows) == 1
            assert d_rows[0].total_requests == 2
            assert d_rows[0].total_tokens == 450

            # 2. totals_by_user
            q_totals = (
                select(
                    tbl.c.user_id,
                    func.count().label('total_requests'),
                    func.sum(tbl.c.input_tokens).label('total_input_tokens'),
                    func.sum(tbl.c.output_tokens).label('total_output_tokens'),
                    func.sum(tbl.c.input_tokens + tbl.c.output_tokens).label(
                        'total_tokens'
                    ),
                    func.sum(tbl.c.total_cost).label('total_cost_usd'),
                )
                .where(
                    in_external(tbl.c.user_id, [1, 2], name='tot_users'),
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .group_by(tbl.c.user_id)
                .settings(**q_settings)
            )
            tot = {
                r.user_id: r.total_cost_usd
                for r in (await conn.execute(q_totals, params_range))
            }
            assert tot == {1: Decimal('4.000000'), 2: Decimal('0.250000')}

            # 3. weekly_totals_by_user
            q_weekly = (
                select(
                    func.toMonday(tbl.c.timestamp).label('week_start'),
                    tbl.c.user_id,
                    func.sum(tbl.c.total_cost).label('total_cost_usd'),
                )
                .where(
                    in_external(tbl.c.user_id, [1, 2], name='wk_users'),
                    tbl.c.total_cost > 0,
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .group_by(literal_column('week_start'), tbl.c.user_id)
                .settings(**q_settings)
            )
            wk_rows = (await conn.execute(q_weekly, params_range)).fetchall()
            assert len(wk_rows) == 2

            # 4. aggregate_refill_spend (nested subquery max(minute_cost))
            min_inner = (
                select(
                    tbl.c.user_id,
                    func.toStartOfMinute(tbl.c.timestamp).label('minute'),
                    func.sum(tbl.c.total_cost).label('minute_cost'),
                    func.max(tbl.c.timestamp).label('last_spend_at'),
                )
                .where(
                    in_external(tbl.c.user_id, [1, 2], name='refill_users'),
                    tbl.c.total_cost > 0,
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .group_by(tbl.c.user_id, literal_column('minute'))
                .subquery('per_minute')
            )
            q_refill = (
                select(
                    min_inner.c.user_id,
                    func.max(min_inner.c.minute_cost).label('peak_minute'),
                    func.max(min_inner.c.last_spend_at).label('last_spend_at'),
                )
                .group_by(min_inner.c.user_id)
                .settings(**q_settings)
            )
            refill = {
                r.user_id: r.peak_minute
                for r in (await conn.execute(q_refill, params_range))
            }
            assert refill[1] == Decimal('4.000000')

            # 5. aggregate_line_spend (same nested peak-minute pattern)
            q_line = (
                select(
                    min_inner.c.user_id,
                    func.max(min_inner.c.minute_cost).label('peak_minute'),
                    func.max(min_inner.c.last_spend_at).label('last_spend_at'),
                )
                .group_by(min_inner.c.user_id)
                .settings(**q_settings)
            )
            line_rows = (await conn.execute(q_line, params_range)).fetchall()
            assert len(line_rows) == 2

            # 6. logs count query
            q_logs_cnt = (
                select(func.count().label('total'))
                .select_from(tbl)
                .where(
                    in_external(tbl.c.key_id, [10, 20], name='cnt_keys'),
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .settings(**q_settings)
            )
            assert (
                await conn.execute(q_logs_cnt, params_range)
            ).scalar_one() == 3

            # 7. logs page query
            q_logs = (
                select(
                    tbl.c.request_id,
                    tbl.c.timestamp,
                    tbl.c.model,
                    tbl.c.total_cost,
                )
                .where(
                    in_external(tbl.c.key_id, [10, 20], name='log_keys'),
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .order_by(tbl.c.timestamp.desc())
                .limit(bindparam('lim'))
                .offset(bindparam('off'))
                .settings(**q_settings)
            )
            l_rows = (
                await conn.execute(
                    q_logs, {**params_range, 'lim': 2, 'off': 0}
                )
            ).fetchall()
            assert [r.request_id for r in l_rows] == ['req-3', 'req-2']

            # 8. resolve_export_cursor (minOrNull + export settings)
            q_cursor = (
                select(func.toUnixTimestamp64Milli(func.minOrNull(
                    tbl.c.timestamp
                )))
                .where(in_external(tbl.c.key_id, [10], name='exp_keys'))
                .settings(**exp_settings)
            )
            lower_ms = (await conn.execute(q_cursor)).scalar_one()
            expected_ms = int(base.timestamp() * 1000)
            assert lower_ms == expected_ms

            # 9. _read_export_window main segment query
            before_dt = func.fromUnixTimestamp64Milli(
                func.toInt64(bindparam('before_ms')), 'UTC'
            )
            win_start_dt = func.fromUnixTimestamp64Milli(
                func.toInt64(bindparam('window_start')), 'UTC'
            )
            q_exp_seg = (
                select(
                    func.toUnixTimestamp64Milli(tbl.c.timestamp).label(
                        'timestamp_ms'
                    ),
                    tbl.c.request_id,
                    tbl.c.model,
                    tbl.c.total_cost,
                )
                .where(
                    in_external(tbl.c.key_id, [10], name='seg_keys'),
                    tbl.c.timestamp < before_dt,
                    tbl.c.timestamp >= win_start_dt,
                )
                .order_by(tbl.c.timestamp.desc(), tbl.c.request_id.desc())
                .limit(bindparam('seg_limit'))
                .settings(**exp_settings)
            )
            seg_rows = (
                await conn.execute(
                    q_exp_seg,
                    {
                        'before_ms': expected_ms + 60_000,
                        'window_start': expected_ms,
                        'seg_limit': 10,
                    },
                )
            ).fetchall()
            assert [r.request_id for r in seg_rows] == ['req-2', 'req-1']

            # 10. _read_export_window boundary tie query
            boundary_dt = func.fromUnixTimestamp64Milli(
                func.toInt64(bindparam('boundary')), 'UTC'
            )
            q_exp_tie = (
                select(
                    func.toUnixTimestamp64Milli(tbl.c.timestamp).label(
                        'timestamp_ms'
                    ),
                    tbl.c.request_id,
                )
                .where(
                    in_external(tbl.c.key_id, [10], name='tie_keys'),
                    tbl.c.timestamp == boundary_dt,
                )
                .order_by(tbl.c.timestamp.desc(), tbl.c.request_id.desc())
                .limit(bindparam('group_limit'))
                .settings(**exp_settings)
            )
            tie_rows = (
                await conn.execute(
                    q_exp_tie, {'boundary': expected_ms, 'group_limit': 5}
                )
            ).fetchall()
            assert [r.request_id for r in tie_rows] == ['req-1']

            # 11. facets
            q_facets = (
                select(
                    tbl.c.model,
                    tbl.c.provider,
                    tbl.c.endpoint,
                    func.count().label('requests'),
                )
                .where(
                    in_external(tbl.c.key_id, [10, 20], name='fac_keys'),
                    tbl.c.timestamp >= start_dt64,
                    tbl.c.timestamp < end_dt64,
                )
                .group_by(tbl.c.model, tbl.c.provider, tbl.c.endpoint)
                .settings(**q_settings)
            )
            fac_rows = (await conn.execute(q_facets, params_range)).fetchall()
            assert len(fac_rows) == 2
    finally:
        await _drop(engine, tbl_name)
        await engine.dispose()

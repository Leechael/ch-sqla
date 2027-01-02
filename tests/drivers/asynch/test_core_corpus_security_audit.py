from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

import pytest
from sqlalchemy import (
    Column,
    MetaData,
    and_,
    bindparam,
    cast,
    distinct,
    func,
    literal,
    literal_column,
    or_,
    tuple_,
)

from clickhouse_sqlalchemy import (
    Lambda,
    Table,
    engines,
    external_table,
    in_external,
    delete,
    insert,
    select,
    union_all,
    update,
    types as ch_types,
)
from tests.drivers.asynch._core_query_helpers import (
    _drop,
    _engine,
    _table_name,
    _uuid,
)

_DENIAL_ACTIONS = (
    'authz.scope_denied',
    'authz.target_denied',
    'authz.ip_denied',
)
_EMAIL_EVENT_TYPES = (
    'email.sent',
    'email.delivered',
    'email.bounced',
    'email.complained',
    'email.suppressed',
)
_PREFERENCE_UNSUBSCRIBED = 'preference.unsubscribed'


def _utc_naive(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
    microsecond: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond)


def _ch_ms(value: datetime) -> str:
    return value.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]


def _ch_us(value: datetime) -> str:
    return value.isoformat()


async def _has_setting(conn: Any, name: str) -> bool:
    sys_settings = Table(
        'settings',
        MetaData(),
        Column('name', ch_types.String),
        schema='system',
    )
    cnt = (
        await conn.execute(
            select(func.count())
            .select_from(sys_settings)
            .where(sys_settings.c.name == name)
        )
    ).scalar_one()
    return bool(cnt)


async def _has_snowflake_fn(conn: Any) -> bool:
    sys_fns = Table(
        'functions',
        MetaData(),
        Column('name', ch_types.String),
        schema='system',
    )
    cnt = (
        await conn.execute(
            select(func.count())
            .select_from(sys_fns)
            .where(sys_fns.c.name == 'generateSnowflakeID')
        )
    ).scalar_one()
    return bool(cnt)


def _snowflake_value(has_fn: bool, fallback_id: int) -> Any:
    if has_fn:
        return func.generateSnowflakeID()
    return fallback_id


def _extract_tag_expr(payload_col: Any, tag_name: str) -> Any:
    """Extract a tag from either JSON object or [{name, value}] array shape."""
    return func.coalesce(
        func.nullIf(
            func.JSONExtractString(payload_col, 'data', 'tags', tag_name),
            '',
        ),
        func.nullIf(
            func.JSONExtractString(
                func.arrayFirst(
                    Lambda(
                        lambda tag: (
                            func.JSONExtractString(tag, 'name') == tag_name
                        )
                    ),
                    func.JSONExtractArrayRaw(payload_col, 'data', 'tags'),
                ),
                'value',
            ),
            '',
        ),
    )


def _unique_email_event_count(email_id_col: Any, condition: Any) -> Any:
    return func.uniqExactIf(
        email_id_col,
        and_(condition, email_id_col.is_not(None), email_id_col != ''),
    ) + func.countIf(
        and_(condition, or_(email_id_col.is_(None), email_id_col == ''))
    )


def _build_activity_table(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('trace_id', ch_types.String),
        Column('user_id', ch_types.UInt64),
        Column('team_id', ch_types.Nullable(ch_types.UInt64)),
        Column('auth_method', ch_types.LowCardinality(ch_types.String)),
        Column('ip_address', ch_types.String),
        Column('request_path', ch_types.String),
        Column('http_method', ch_types.LowCardinality(ch_types.String)),
        Column('response_code', ch_types.UInt16),
        Column('request_time', ch_types.DateTime64(3)),
        Column('user_agent', ch_types.String),
        Column('region_country', ch_types.LowCardinality(ch_types.String)),
        Column('origin_page', ch_types.String),
        Column('token_prefix', ch_types.Nullable(ch_types.String)),
        Column('credential_id', ch_types.Nullable(ch_types.UInt64)),
        Column('credential_type', ch_types.Nullable(ch_types.String)),
        Column('credential_source', ch_types.String),
        Column('credential_name', ch_types.String),
        Column('service_account_id', ch_types.Nullable(ch_types.UInt64)),
        Column('duration_ms', ch_types.Nullable(ch_types.UInt32)),
        Column('authz_decision', ch_types.Nullable(ch_types.String)),
        Column('authz_permissions', ch_types.Array(ch_types.String)),
        Column('authz_failed_permission', ch_types.Nullable(ch_types.String)),
        Column('authz_role', ch_types.Nullable(ch_types.String)),
        Column('authz_auth_method', ch_types.Nullable(ch_types.String)),
        Column('device_id', ch_types.String),
        Column('fingerprint_hash', ch_types.String),
        engines.MergeTree(
            order_by=('request_time', 'user_id', 'snowflake_id')
        ),
    )


def _build_mail_log_table(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('event_type', ch_types.String),
        Column('created_at', ch_types.DateTime64(6)),
        Column('email_id', ch_types.Nullable(ch_types.String)),
        Column('from', ch_types.Nullable(ch_types.String)),
        Column('to', ch_types.Array(ch_types.String)),
        Column('subject', ch_types.Nullable(ch_types.String)),
        Column('data_created_at', ch_types.Nullable(ch_types.DateTime64(6))),
        Column('raw_payload', ch_types.String),
        Column('related_user_id', ch_types.Nullable(ch_types.UInt64)),
        engines.MergeTree(order_by=('created_at', 'snowflake_id')),
    )


def _build_signup_log_table(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('ip', ch_types.String),
        Column('email', ch_types.String),
        Column('table_id', ch_types.String),
        Column('user_agent', ch_types.String),
        Column('headers', ch_types.String),
        Column('registered_at', ch_types.DateTime),
        Column('is_reachable', ch_types.String),
        engines.MergeTree(order_by=('registered_at', 'snowflake_id')),
    )


def _build_quotes_table(name: str, meta: MetaData) -> Table:
    return Table(
        name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('version', ch_types.UInt16),
        Column('ak_type', ch_types.String),
        Column('tee_type', ch_types.String),
        Column('qe_vendor', ch_types.String),
        Column('user_data', ch_types.String),
        Column('tee_tcb_svn', ch_types.String),
        Column('mrseam', ch_types.String),
        Column('mrsignerseam', ch_types.String),
        Column('seamattributes', ch_types.String),
        Column('tdattributes', ch_types.String),
        Column('xfam', ch_types.String),
        Column('mrtd', ch_types.String),
        Column('mrconfig', ch_types.String),
        Column('mrowner', ch_types.String),
        Column('mrownerconfig', ch_types.String),
        Column('rtmr0', ch_types.String),
        Column('rtmr1', ch_types.String),
        Column('rtmr2', ch_types.String),
        Column('rtmr3', ch_types.String),
        Column('reportdata', ch_types.String),
        Column('cert_data', ch_types.String),
        Column('checksum', ch_types.String),
        Column('content', ch_types.String),
        Column('fmspc', ch_types.String),
        Column('created_at', ch_types.DateTime64(3)),
        Column('verified', ch_types.UInt8),
        Column('verified_at', ch_types.Nullable(ch_types.DateTime64(3))),
        Column('ppid', ch_types.String),
        engines.MergeTree(order_by=('checksum', 'created_at')),
    )


@pytest.mark.asyncio
async def test_last_activity_final_lookups():
    """Simulate last_activity FINAL queries from admin list/detail views."""
    table_name = _table_name('last_activity')
    meta = MetaData()
    last_activity = Table(
        table_name,
        meta,
        Column('user_id', ch_types.UInt64),
        Column('last_activity_at', ch_types.DateTime),
        Column('last_auth_method', ch_types.LowCardinality(ch_types.String)),
        Column('version', ch_types.UInt64),
        engines.ReplacingMergeTree('version', order_by='user_id'),
    )
    engine = _engine()
    try:
        t1 = _utc_naive(2026, 5, 1, 10, 0, 0)
        t2 = _utc_naive(2026, 5, 2, 12, 0, 0)
        t3 = _utc_naive(2026, 5, 3, 14, 0, 0)
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(last_activity),
                [
                    {
                        'user_id': 1,
                        'last_activity_at': t1,
                        'last_auth_method': 'session',
                        'version': 1,
                    },
                    {
                        'user_id': 1,
                        'last_activity_at': t3,
                        'last_auth_method': 'api_token',
                        'version': 2,
                    },
                    {
                        'user_id': 2,
                        'last_activity_at': t2,
                        'last_auth_method': 'oauth',
                        'version': 1,
                    },
                ],
            )

        async with engine.connect() as conn:
            # Admin workspace list: expanding IN on FINAL
            q_ws = (
                select(
                    last_activity.c.user_id,
                    last_activity.c.last_activity_at,
                )
                .final()
                .where(
                    last_activity.c.user_id.in_(
                        bindparam('user_ids', expanding=True)
                    )
                )
            )
            ws_rows = (
                await conn.execute(q_ws, {'user_ids': [1, 2, 99]})
            ).fetchall()
            ws_map = {int(r[0]): r[1] for r in ws_rows}
            assert ws_map == {1: t3, 2: t2}

            # Admin user detail: single user with toString(last_auth_method)
            q_crud = (
                select(
                    last_activity.c.last_activity_at,
                    func.toString(last_activity.c.last_auth_method).label(
                        'last_auth_method'
                    ),
                )
                .final()
                .where(last_activity.c.user_id == bindparam('user_id'))
            )
            crud_row = (await conn.execute(q_crud, {'user_id': 1})).fetchone()
            assert crud_row == (t3, 'api_token')

            # Admin user list (1): before/after filter on FINAL
            q_range = (
                select(last_activity.c.user_id)
                .final()
                .where(
                    last_activity.c.last_activity_at < bindparam('before'),
                    last_activity.c.last_activity_at > bindparam('after'),
                )
            )
            range_ids = (
                await conn.execute(
                    q_range,
                    {
                        'after': _utc_naive(2026, 5, 1, 12, 0, 0),
                        'before': _utc_naive(2026, 5, 3, 0, 0, 0),
                    },
                )
            ).scalars().all()
            assert range_ids == [2]

            # Admin user list (2): all active users scan on FINAL
            all_ids = set(
                (await conn.execute(select(last_activity.c.user_id).final()))
                .scalars()
                .all()
            )
            assert all_ids == {1, 2}

            # Admin user list (3): batch user lookup with auth method
            q_batch = (
                select(
                    last_activity.c.user_id,
                    last_activity.c.last_activity_at,
                    func.toString(last_activity.c.last_auth_method).label(
                        'last_auth_method'
                    ),
                )
                .final()
                .where(
                    in_external(
                        last_activity.c.user_id,
                        [1, 2],
                        name='user_scope',
                    )
                )
                .order_by(last_activity.c.user_id)
            )
            batch_rows = (await conn.execute(q_batch)).fetchall()
            assert [(int(r[0]), r[2]) for r in batch_rows] == [
                (1, 'api_token'),
                (2, 'oauth'),
            ]

            # Admin workspace detail: single creator lookup on FINAL
            q_detail = (
                select(last_activity.c.last_activity_at)
                .final()
                .where(last_activity.c.user_id == bindparam('user_id'))
            )
            assert (
                await conn.execute(q_detail, {'user_id': 2})
            ).scalar() == t2
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_activity_logs_inserts_and_aggregations():
    """Simulate activity log writes and GROUP BY/HAVING reads."""
    table_name = _table_name('activity_logs')
    meta = MetaData()
    activity = _build_activity_table(table_name, meta)
    engine = _engine()
    try:
        t1 = _utc_naive(2026, 6, 1, 10, 15, 0)
        t2 = _utc_naive(2026, 6, 1, 10, 45, 0)
        t3 = _utc_naive(2026, 6, 1, 12, 0, 0)
        async_opts = {
            'settings': {'async_insert': 1, 'wait_for_async_insert': 1}
        }
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            has_sf = await _has_snowflake_fn(conn)

            # Middleware full 27-col insert with generateSnowflakeID()
            await conn.execute(
                insert(activity).values(
                    snowflake_id=_snowflake_value(has_sf, 1001),
                    trace_id='trace-mw-1',
                    user_id=10,
                    team_id=100,
                    auth_method='session',
                    ip_address='203.0.113.10',
                    request_path='/api/v1/workspaces',
                    http_method='GET',
                    response_code=200,
                    request_time=t1,
                    user_agent='Agent/1.0',
                    region_country='US',
                    origin_page='/workspaces',
                    token_prefix=None,
                    credential_id=None,
                    credential_type=None,
                    credential_source='',
                    credential_name='',
                    service_account_id=None,
                    duration_ms=42,
                    authz_decision='allow',
                    authz_permissions=['read:workspace'],
                    authz_failed_permission=None,
                    authz_role='owner',
                    authz_auth_method='session',
                    device_id='dev-1',
                    fingerprint_hash='fp-1',
                ),
                execution_options=async_opts,
            )

            # API token creation event insert
            await conn.execute(
                insert(activity).values(
                    snowflake_id=_snowflake_value(has_sf, 1002),
                    trace_id='token_create_55',
                    user_id=10,
                    auth_method='api_token',
                    ip_address='203.0.113.10',
                    request_path='/api/v1/tokens',
                    http_method='POST',
                    response_code=201,
                    request_time=t2,
                ),
                execution_options=async_opts,
            )
            await conn.execute(
                insert(activity).values(
                    snowflake_id=_snowflake_value(has_sf, 1003),
                    trace_id='trace-u20',
                    user_id=20,
                    auth_method='session',
                    ip_address='203.0.113.20',
                    request_path='/api/v1/nodes',
                    http_method='GET',
                    response_code=200,
                    request_time=t3,
                ),
                execution_options=async_opts,
            )

        async with engine.connect() as conn:
            # Creator last activity filter: GROUP BY HAVING max(request_time)
            last_act = func.max(activity.c.request_time)
            q_having = (
                select(activity.c.user_id, last_act.label('last_activity_at'))
                .group_by(activity.c.user_id)
                .having(
                    and_(
                        last_act >= bindparam('start'),
                        last_act <= bindparam('end'),
                    )
                )
            )
            having_rows = (
                await conn.execute(
                    q_having,
                    {
                        'start': _utc_naive(2026, 6, 1, 10, 30, 0),
                        'end': _utc_naive(2026, 6, 1, 11, 0, 0),
                    },
                )
            ).fetchall()
            assert [int(r[0]) for r in having_rows] == [10]

            # Batch creator last activity map / marketing sync batch lookup
            q_map = (
                select(
                    activity.c.user_id,
                    func.max(activity.c.request_time).label(
                        'last_activity_at'
                    ),
                )
                .where(
                    activity.c.user_id.in_(
                        bindparam('user_ids', expanding=True)
                    )
                )
                .group_by(activity.c.user_id)
                .order_by(activity.c.user_id)
            )
            map_rows = (
                await conn.execute(q_map, {'user_ids': [10, 20]})
            ).fetchall()
            assert [(int(r[0]), r[1]) for r in map_rows] == [
                (10, t2),
                (20, t3),
            ]

            # Marketing sync: active users in time window
            q_sync = (
                select(
                    activity.c.user_id,
                    func.max(activity.c.request_time).label(
                        'last_activity_at'
                    ),
                )
                .where(
                    activity.c.request_time >= bindparam('since'),
                    activity.c.request_time <= bindparam('until'),
                )
                .group_by(activity.c.user_id)
                .order_by(activity.c.user_id)
            )
            sync_rows = (
                await conn.execute(
                    q_sync,
                    {
                        'since': _utc_naive(2026, 6, 1, 10, 0, 0),
                        'until': _utc_naive(2026, 6, 1, 11, 0, 0),
                    },
                )
            ).fetchall()
            assert [(int(r[0]), r[1]) for r in sync_rows] == [(10, t2)]
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_attestation_quotes_crud_and_mutation():
    """Simulate attestation quote storage, lookups, and ALTER TABLE UPDATE."""
    table_name = _table_name('attestation_quotes')
    meta = MetaData()
    quotes = _build_quotes_table(table_name, meta)
    engine = _engine()
    try:
        t1 = _utc_naive(2026, 6, 2, 9, 0, 0)
        t2 = _utc_naive(2026, 6, 2, 10, 0, 0)
        t_ver = _utc_naive(2026, 6, 2, 11, 0, 0)
        base_hex = '0x' + 'aa' * 4

        def _row(
            sf_val: Any,
            checksum: str,
            content: str,
            ts: datetime,
            ver: int,
        ) -> dict[str, Any]:
            return {
                'snowflake_id': sf_val,
                'version': 4,
                'ak_type': 'ECDSA_P256',
                'tee_type': 'TDX',
                'qe_vendor': base_hex,
                'user_data': base_hex,
                'tee_tcb_svn': base_hex,
                'mrseam': base_hex,
                'mrsignerseam': base_hex,
                'seamattributes': base_hex,
                'tdattributes': base_hex,
                'xfam': base_hex,
                'mrtd': base_hex,
                'mrconfig': base_hex,
                'mrowner': base_hex,
                'mrownerconfig': base_hex,
                'rtmr0': base_hex,
                'rtmr1': base_hex,
                'rtmr2': base_hex,
                'rtmr3': base_hex,
                'reportdata': base_hex,
                'cert_data': 'cert-pem',
                'checksum': checksum,
                'content': content,
                'fmspc': '00606a000000',
                'created_at': ts,
                'verified': ver,
                'verified_at': ts if ver else None,
                'ppid': 'ppid-1',
            }

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            has_sf = await _has_snowflake_fn(conn)

            # save_quote (29-col insert)
            await conn.execute(
                insert(quotes).values(
                    **_row(
                        _snowflake_value(has_sf, 2001),
                        'chk-1',
                        '0x0102',
                        t1,
                        0,
                    )
                )
            )
            await conn.execute(
                insert(quotes).values(
                    **_row(
                        _snowflake_value(has_sf, 2002),
                        'chk-1',
                        '0x0103',
                        t2,
                        1,
                    )
                )
            )
            await conn.execute(
                insert(quotes).values(
                    **_row(
                        _snowflake_value(has_sf, 2003),
                        'chk-2',
                        '0x0201',
                        t2,
                        1,
                    )
                )
            )

        async with engine.connect() as conn:
            # get_quote_by_checksum (SELECT *)
            q_all = (
                select(quotes)
                .where(quotes.c.checksum == bindparam('checksum'))
                .limit(1)
            )
            row_all = (
                await conn.execute(q_all, {'checksum': 'chk-2'})
            ).fetchone()
            assert row_all is not None and row_all.content == '0x0201'

            # verify_quote verdict check
            q_verify = select(
                quotes.c.verified,
                quotes.c.verified_at,
                quotes.c.created_at,
                quotes.c.content,
            ).where(quotes.c.checksum == bindparam('checksum'))
            assert (
                await conn.execute(q_verify, {'checksum': 'chk-2'})
            ).fetchone().verified == 1

            # public attestations (1): handle_list_recent
            q_recent = (
                select(
                    quotes.c.checksum,
                    quotes.c.verified,
                    quotes.c.created_at,
                    quotes.c.verified_at,
                )
                .order_by(quotes.c.created_at.desc(), quotes.c.checksum.asc())
                .limit(bindparam('limit'))
                .offset(bindparam('skip'))
            )
            recent = (
                await conn.execute(q_recent, {'limit': 2, 'skip': 0})
            ).fetchall()
            assert len(recent) == 2

            # public attestations (2): handle_view (27 cols)
            q_view = (
                select(
                    quotes.c.version,
                    quotes.c.ak_type,
                    quotes.c.tee_type,
                    quotes.c.qe_vendor,
                    quotes.c.user_data,
                    quotes.c.tee_tcb_svn,
                    quotes.c.mrseam,
                    quotes.c.mrsignerseam,
                    quotes.c.seamattributes,
                    quotes.c.tdattributes,
                    quotes.c.xfam,
                    quotes.c.mrtd,
                    quotes.c.mrconfig,
                    quotes.c.mrowner,
                    quotes.c.mrownerconfig,
                    quotes.c.rtmr0,
                    quotes.c.rtmr1,
                    quotes.c.rtmr2,
                    quotes.c.rtmr3,
                    quotes.c.reportdata,
                    quotes.c.cert_data,
                    quotes.c.verified,
                    quotes.c.verified_at,
                    quotes.c.created_at,
                    quotes.c.checksum,
                    quotes.c.ppid,
                    quotes.c.content,
                )
                .where(quotes.c.checksum == bindparam('checksum'))
                .order_by(quotes.c.created_at.asc(), quotes.c.content.asc())
                .limit(1)
            )
            view_row = (
                await conn.execute(q_view, {'checksum': 'chk-1'})
            ).fetchone()
            assert view_row.content == '0x0102'

            # public attestations (3): get_collateral main query (22 cols)
            q_coll = select(
                quotes.c.version,
                quotes.c.ak_type,
                quotes.c.tee_type,
                quotes.c.qe_vendor,
                quotes.c.user_data,
                quotes.c.tee_tcb_svn,
                quotes.c.mrseam,
                quotes.c.mrsignerseam,
                quotes.c.seamattributes,
                quotes.c.tdattributes,
                quotes.c.xfam,
                quotes.c.mrtd,
                quotes.c.mrconfig,
                quotes.c.mrowner,
                quotes.c.mrownerconfig,
                quotes.c.rtmr0,
                quotes.c.rtmr1,
                quotes.c.rtmr2,
                quotes.c.rtmr3,
                quotes.c.reportdata,
                quotes.c.cert_data,
                quotes.c.verified,
            ).where(quotes.c.checksum == bindparam('checksum'))
            assert (
                await conn.execute(q_coll, {'checksum': 'chk-2'})
            ).fetchone().cert_data == 'cert-pem'

            # public attestations (4): get_collateral legacy content lookup
            q_coll_c = select(quotes.c.content).where(
                quotes.c.checksum == bindparam('checksum')
            )
            assert (
                await conn.execute(q_coll_c, {'checksum': 'chk-2'})
            ).scalar() == '0x0201'

            # public attestations (5): _stored_content tie-broken oldest
            q_stored = (
                select(quotes.c.content)
                .where(quotes.c.checksum == bindparam('checksum'))
                .order_by(quotes.c.created_at.asc(), quotes.c.content.asc())
                .limit(1)
            )
            assert (
                await conn.execute(q_stored, {'checksum': 'chk-1'})
            ).scalar() == '0x0102'

            # admin attestation refresh (since branch, include_content=False)
            q_ref_since = (
                select(
                    quotes.c.checksum,
                    quotes.c.verified,
                    quotes.c.verified_at,
                    quotes.c.created_at,
                )
                .where(quotes.c.created_at >= bindparam('since'))
                .order_by(quotes.c.created_at.asc())
                .limit(bindparam('limit'))
            )
            ref_since = (
                await conn.execute(
                    q_ref_since, {'since': t2, 'limit': 10}
                )
            ).fetchall()
            assert len(ref_since) == 2

            # admin attestation refresh (checksums branch via in_external)
            q_ref_chk = (
                select(
                    quotes.c.checksum,
                    quotes.c.verified,
                    quotes.c.verified_at,
                    quotes.c.created_at,
                    quotes.c.content,
                )
                .where(
                    in_external(
                        quotes.c.checksum,
                        ['chk-1', 'chk-missing'],
                        name='checksum_scope',
                    )
                )
                .order_by(quotes.c.created_at.asc(), quotes.c.content.asc())
            )
            ref_chk = (await conn.execute(q_ref_chk)).fetchall()
            assert [r.content for r in ref_chk] == ['0x0102', '0x0103']

        # admin attestation mutation: ALTER TABLE ... UPDATE
        async with engine.begin() as conn:
            stmt_upd = (
                update(quotes)
                .where(
                    quotes.c.checksum == bindparam('b_checksum'),
                    quotes.c.content == bindparam('b_content'),
                )
                .values(
                    verified=bindparam('b_verified'),
                    verified_at=bindparam('b_verified_at'),
                )
            )
            await conn.execute(
                stmt_upd,
                {
                    'b_checksum': 'chk-1',
                    'b_content': '0x0102',
                    'b_verified': 1,
                    'b_verified_at': t_ver,
                },
                execution_options={'settings': {'mutations_sync': 1}},
            )

        async with engine.connect() as conn:
            updated = (
                await conn.execute(
                    select(quotes.c.verified, quotes.c.verified_at).where(
                        quotes.c.checksum == 'chk-1',
                        quotes.c.content == '0x0102',
                    )
                )
            ).fetchone()
            assert updated == (1, t_ver)
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mail_webhook_logs_and_tag_lambdas():
    """Simulate mail webhook writes, JSON tag Lambdas, and analytics."""
    table_name = _table_name('mail_webhook_logs')
    meta = MetaData()
    mail_logs = _build_mail_log_table(table_name, meta)
    engine = _engine()
    try:
        t0 = _utc_naive(2026, 6, 3, 9, 0, 0)
        t1 = _utc_naive(2026, 6, 3, 10, 0, 0)
        t2 = _utc_naive(2026, 6, 3, 10, 5, 0)
        t3 = _utc_naive(2026, 6, 3, 10, 10, 0)
        t4 = _utc_naive(2026, 6, 3, 10, 15, 0)
        t_end = _utc_naive(2026, 6, 3, 12, 0, 0)
        async_opts = {
            'settings': {'async_insert': 1, 'wait_for_async_insert': 1}
        }

        payload_obj_tags = json.dumps(
            {
                'data': {
                    'tags': {
                        'topic': 'product',
                        'template': 'welcome_v1',
                        'campaign': 'onboarding',
                    },
                    'click': {'link': 'https://example.test/docs'},
                }
            }
        )
        payload_list_tags = json.dumps(
            {
                'data': {
                    'tags': [
                        {'name': 'topic', 'value': 'product'},
                        {'name': 'template', 'value': 'welcome_v1'},
                        {'name': 'campaign', 'value': 'onboarding'},
                    ],
                    'bounce': {'type': 'Permanent'},
                }
            }
        )
        payload_unsub = json.dumps(
            {
                'type': _PREFERENCE_UNSUBSCRIBED,
                'data': {
                    'topic': 'product',
                    'template': 'welcome_v1',
                    'channel': 'one_click',
                },
            }
        )

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            has_sf = await _has_snowflake_fn(conn)

            # Webhook ingest inserts (object and array tag shapes)
            for idx, (ev, ts, eid, payload, uid, recipients) in enumerate(
                [
                    (
                        'email.sent',
                        t1,
                        'em-1',
                        payload_obj_tags,
                        101,
                        ['Alice@Example.Test'],
                    ),
                    (
                        'email.delivered',
                        t1 + timedelta(seconds=5),
                        'em-1',
                        payload_obj_tags,
                        101,
                        ['Alice@Example.Test'],
                    ),
                    (
                        'email.opened',
                        t2,
                        'em-1',
                        payload_obj_tags,
                        101,
                        ['Alice@Example.Test'],
                    ),
                    (
                        'email.clicked',
                        t3,
                        'em-1',
                        payload_obj_tags,
                        101,
                        ['Alice@Example.Test'],
                    ),
                    (
                        'email.bounced',
                        t4,
                        'em-2',
                        payload_list_tags,
                        102,
                        ['bob@example.test'],
                    ),
                ],
                start=1,
            ):
                await conn.execute(
                    insert(mail_logs).values(
                        snowflake_id=_snowflake_value(has_sf, 3000 + idx),
                        event_type=ev,
                        created_at=ts,
                        email_id=eid,
                        **{'from': 'noreply@example.test', 'to': recipients},
                        subject='Welcome aboard',
                        data_created_at=ts,
                        raw_payload=payload,
                        related_user_id=uid,
                    ),
                    execution_options=async_opts,
                )

            # record_unsubscribe_attribution: purge-safe NULL PII insert
            await conn.execute(
                insert(mail_logs).values(
                    snowflake_id=_snowflake_value(has_sf, 3099),
                    event_type=_PREFERENCE_UNSUBSCRIBED,
                    created_at=t4 + timedelta(seconds=30),
                    email_id=None,
                    **{'from': None, 'to': []},
                    subject=None,
                    data_created_at=t4 + timedelta(seconds=30),
                    raw_payload=payload_unsub,
                    related_user_id=101,
                ),
                execution_options=async_opts,
            )

        topic_expr = _extract_tag_expr(mail_logs.c.raw_payload, 'topic')
        template_expr = _extract_tag_expr(mail_logs.c.raw_payload, 'template')
        campaign_expr = _extract_tag_expr(mail_logs.c.raw_payload, 'campaign')
        since_dt = func.toDateTime64(bindparam('since'), 6)
        until_dt = func.toDateTime64(bindparam('until'), 6)
        window_params = {'since': _ch_us(t0), 'until': _ch_us(t_end)}

        async with engine.connect() as conn:
            # 1. search: arrayFirst tag Lambdas + arrayExists recipient Lambda
            q_search = (
                select(
                    mail_logs.c.event_type,
                    mail_logs.c.created_at,
                    mail_logs.c.email_id,
                    mail_logs.c['from'].label('sender'),
                    mail_logs.c['to'],
                    mail_logs.c.subject,
                    mail_logs.c.related_user_id,
                    topic_expr.label('topic'),
                    template_expr.label('template'),
                    campaign_expr.label('campaign'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    func.arrayExists(
                        Lambda(
                            lambda address: func.positionCaseInsensitiveUTF8(
                                address, bindparam('recipient')
                            )
                            > 0
                        ),
                        mail_logs.c['to'],
                    ),
                    func.positionCaseInsensitiveUTF8(
                        mail_logs.c.subject, bindparam('subject')
                    )
                    > 0,
                    campaign_expr == bindparam('campaign'),
                )
                .order_by(mail_logs.c.created_at.desc())
                .limit(bindparam('limit'))
            )
            found = (
                await conn.execute(
                    q_search,
                    {
                        **window_params,
                        'recipient': 'bob@',
                        'subject': 'welcome',
                        'campaign': 'onboarding',
                        'limit': 10,
                    },
                )
            ).fetchall()
            assert len(found) == 1
            row0 = found[0]
            assert (row0.event_type, row0.topic, row0.campaign) == (
                'email.bounced',
                'product',
                'onboarding',
            )

            # 2. fetch_deliverability_health
            sent_cnt = _unique_email_event_count(
                mail_logs.c.email_id, mail_logs.c.event_type == 'email.sent'
            )
            deliv_cnt = _unique_email_event_count(
                mail_logs.c.email_id,
                mail_logs.c.event_type == 'email.delivered',
            )
            bounce_cnt = _unique_email_event_count(
                mail_logs.c.email_id, mail_logs.c.event_type == 'email.bounced'
            )
            hard_bounce_cnt = _unique_email_event_count(
                mail_logs.c.email_id,
                and_(
                    mail_logs.c.event_type == 'email.bounced',
                    func.lowerUTF8(
                        func.JSONExtractString(
                            mail_logs.c.raw_payload, 'data', 'bounce', 'type'
                        )
                    ).in_(['permanent', 'hard']),
                ),
            )
            q_health = (
                select(
                    topic_expr.label('topic'),
                    template_expr.label('template'),
                    sent_cnt.label('sent_count'),
                    deliv_cnt.label('delivered_count'),
                    bounce_cnt.label('bounced_count'),
                    hard_bounce_cnt.label('hard_bounced_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.complained',
                    ).label('complained_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.suppressed',
                    ).label('suppressed_count'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    mail_logs.c.event_type.in_(_EMAIL_EVENT_TYPES),
                )
                .group_by(literal_column('topic'), literal_column('template'))
                .order_by(
                    literal_column('sent_count').desc(),
                    literal_column('delivered_count').desc(),
                    literal_column('topic').asc().nulls_last(),
                    literal_column('template').asc().nulls_last(),
                )
            )
            health = (await conn.execute(q_health, window_params)).fetchall()
            assert len(health) == 1
            assert (
                health[0].sent_count,
                health[0].delivered_count,
                health[0].bounced_count,
                health[0].hard_bounced_count,
            ) == (1, 1, 1, 1)

            # 3. fetch_engagement_metrics
            q_eng = (
                select(
                    campaign_expr.label('campaign'),
                    template_expr.label('template'),
                    deliv_cnt.label('delivered_count'),
                    func.countIf(
                        mail_logs.c.event_type == 'email.opened'
                    ).label('open_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.opened',
                    ).label('unique_open_count'),
                    func.countIf(
                        mail_logs.c.event_type == 'email.clicked'
                    ).label('click_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.clicked',
                    ).label('unique_click_count'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    mail_logs.c.event_type.in_(
                        ['email.delivered', 'email.opened', 'email.clicked']
                    ),
                )
                .group_by(
                    literal_column('campaign'), literal_column('template')
                )
                .order_by(
                    literal_column('delivered_count').desc(),
                    literal_column('unique_click_count').desc(),
                    literal_column('campaign').asc().nulls_last(),
                )
            )
            eng = (await conn.execute(q_eng, window_params)).fetchone()
            assert (eng.delivered_count, eng.open_count, eng.click_count) == (
                1,
                1,
                1,
            )

            # 4. fetch_flow_step_metrics
            q_flow = (
                select(
                    campaign_expr.label('campaign'),
                    template_expr.label('template'),
                    sent_cnt.label('sent_count'),
                    deliv_cnt.label('delivered_count'),
                    func.countIf(
                        mail_logs.c.event_type == 'email.opened'
                    ).label('open_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.opened',
                    ).label('unique_open_count'),
                    func.countIf(
                        mail_logs.c.event_type == 'email.clicked'
                    ).label('click_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.clicked',
                    ).label('unique_click_count'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    mail_logs.c.event_type.in_(
                        [
                            'email.sent',
                            'email.delivered',
                            'email.opened',
                            'email.clicked',
                        ]
                    ),
                )
                .group_by(
                    literal_column('campaign'), literal_column('template')
                )
                .order_by(
                    literal_column('sent_count').desc(),
                    literal_column('campaign').asc().nulls_last(),
                )
            )
            flow = (await conn.execute(q_flow, window_params)).fetchone()
            assert flow.sent_count == 1 and flow.unique_click_count == 1

            # 5. fetch_top_clicked_links
            link_expr = func.JSONExtractString(
                mail_logs.c.raw_payload, 'data', 'click', 'link'
            )
            q_links = (
                select(
                    campaign_expr.label('campaign'),
                    template_expr.label('template'),
                    link_expr.label('link'),
                    func.count().label('click_count'),
                    _unique_email_event_count(
                        mail_logs.c.email_id,
                        mail_logs.c.event_type == 'email.clicked',
                    ).label('unique_click_count'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    mail_logs.c.event_type == 'email.clicked',
                    link_expr != '',
                )
                .group_by(
                    literal_column('campaign'),
                    literal_column('template'),
                    literal_column('link'),
                )
                .order_by(literal_column('click_count').desc())
                .limit(bindparam('limit'))
            )
            links = (
                await conn.execute(q_links, {**window_params, 'limit': 20})
            ).fetchall()
            assert links[0].link == 'https://example.test/docs'

            # 6. fetch_campaign_user_touches (minIf + toNullable)
            q_touches = (
                select(
                    campaign_expr.label('campaign'),
                    mail_logs.c.related_user_id.label('user_id'),
                    func.minIf(
                        func.toNullable(mail_logs.c.created_at),
                        mail_logs.c.event_type == 'email.delivered',
                    ).label('first_delivered_at'),
                    func.minIf(
                        func.toNullable(mail_logs.c.created_at),
                        mail_logs.c.event_type == 'email.opened',
                    ).label('first_opened_at'),
                    func.minIf(
                        func.toNullable(mail_logs.c.created_at),
                        mail_logs.c.event_type == 'email.clicked',
                    ).label('first_clicked_at'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    mail_logs.c.event_type.in_(
                        ['email.delivered', 'email.opened', 'email.clicked']
                    ),
                    mail_logs.c.related_user_id.is_not(None),
                    campaign_expr.is_not(None),
                )
                .group_by(
                    literal_column('campaign'), literal_column('user_id')
                )
                .order_by(
                    literal_column('campaign').asc(),
                    literal_column('user_id').asc(),
                )
            )
            touches = (await conn.execute(q_touches, window_params)).fetchall()
            assert len(touches) == 1 and int(touches[0].user_id) == 101
            assert touches[0].first_clicked_at == t3

            # 7. fetch_unsubscribe_attribution
            unsub_topic = func.coalesce(
                topic_expr,
                func.nullIf(
                    func.JSONExtractString(
                        mail_logs.c.raw_payload, 'data', 'topic'
                    ),
                    '',
                ),
            )
            unsub_template = func.coalesce(
                template_expr,
                func.nullIf(
                    func.JSONExtractString(
                        mail_logs.c.raw_payload, 'data', 'template'
                    ),
                    '',
                ),
            )
            q_unsub = (
                select(
                    unsub_topic.label('topic'),
                    unsub_template.label('template'),
                    sent_cnt.label('sent_count'),
                    deliv_cnt.label('delivered_count'),
                    func.countIf(
                        mail_logs.c.event_type == bindparam('unsub_ev')
                    ).label('unsubscribe_count'),
                    func.countIf(
                        and_(
                            mail_logs.c.event_type == bindparam('unsub_ev'),
                            func.JSONExtractString(
                                mail_logs.c.raw_payload, 'data', 'channel'
                            )
                            == 'one_click',
                        )
                    ).label('one_click_count'),
                    func.countIf(
                        and_(
                            mail_logs.c.event_type == bindparam('unsub_ev'),
                            func.JSONExtractString(
                                mail_logs.c.raw_payload, 'data', 'channel'
                            )
                            == 'preference_center',
                        )
                    ).label('preference_center_count'),
                    func.uniqExactIf(
                        mail_logs.c.related_user_id,
                        and_(
                            mail_logs.c.event_type == bindparam('unsub_ev'),
                            mail_logs.c.related_user_id.is_not(None),
                        ),
                    ).label('unique_unsubscribed_users'),
                )
                .where(
                    mail_logs.c.created_at >= since_dt,
                    mail_logs.c.created_at < until_dt,
                    mail_logs.c.event_type.in_(
                        [
                            'email.sent',
                            'email.delivered',
                            _PREFERENCE_UNSUBSCRIBED,
                        ]
                    ),
                )
                .group_by(literal_column('topic'), literal_column('template'))
                .having(literal_column('unsubscribe_count') > 0)
                .order_by(
                    literal_column('unsubscribe_count').desc(),
                    literal_column('topic').asc().nulls_last(),
                )
            )
            unsub_rows = (
                await conn.execute(
                    q_unsub,
                    {**window_params, 'unsub_ev': _PREFERENCE_UNSUBSCRIBED},
                )
            ).fetchall()
            assert len(unsub_rows) == 1
            assert (
                unsub_rows[0].unsubscribe_count,
                unsub_rows[0].one_click_count,
                unsub_rows[0].unique_unsubscribed_users,
            ) == (1, 1, 1)

            # Marketing dedup (1): has_sent
            q_has_sent = (
                select(literal(1))
                .select_from(mail_logs)
                .where(
                    mail_logs.c.related_user_id == bindparam('user_id'),
                    mail_logs.c.event_type.in_(
                        ['email.sent', 'email.delivered']
                    ),
                    campaign_expr == bindparam('campaign'),
                    template_expr == bindparam('template'),
                    mail_logs.c.created_at >= since_dt,
                )
                .limit(1)
            )
            assert (
                await conn.execute(
                    q_has_sent,
                    {
                        'user_id': 101,
                        'campaign': 'onboarding',
                        'template': 'welcome_v1',
                        'since': _ch_us(t0),
                    },
                )
            ).first() is not None

            # Marketing dedup (2): fetch_already_sent_user_ids
            q_sent_ids = select(distinct(mail_logs.c.related_user_id)).where(
                mail_logs.c.related_user_id.is_not(None),
                mail_logs.c.event_type.in_(['email.sent', 'email.delivered']),
                campaign_expr == bindparam('campaign'),
                template_expr == bindparam('template'),
                mail_logs.c.created_at >= since_dt,
            )
            sent_ids = (
                await conn.execute(
                    q_sent_ids,
                    {
                        'campaign': 'onboarding',
                        'template': 'welcome_v1',
                        'since': _ch_us(t0),
                    },
                )
            ).scalars().all()
            assert set(int(x) for x in sent_ids) == {101}
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_signup_ip_risk_and_bounce_check():
    """Simulate signup logging, IP risk cache lookup, and bounce check."""
    signup_name = _table_name('signup_logs')
    risk_name = _table_name('ip_risk_logs')
    mail_name = _table_name('mail_bounce_logs')
    meta = MetaData()
    signup_logs = _build_signup_log_table(signup_name, meta)
    ip_risk = Table(
        risk_name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('ip', ch_types.String),
        Column('score', ch_types.UInt16),
        Column('risk', ch_types.String),
        Column('is_datacenter', ch_types.UInt8),
        Column('is_vpn', ch_types.UInt8),
        Column('is_private_relay', ch_types.UInt8),
        Column('is_cloud_provider', ch_types.UInt8),
        Column('is_search_engine', ch_types.UInt8),
        Column('is_blacklisted_external', ch_types.UInt8),
        Column('raw_payload', ch_types.String),
        Column('created_at', ch_types.DateTime),
        engines.MergeTree(order_by=('ip', 'created_at')),
    )
    mail_logs = _build_mail_log_table(mail_name, meta)
    engine = _engine()
    try:
        now = _utc_naive(2026, 6, 4, 12, 0, 0)
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            has_sf = await _has_snowflake_fn(conn)

            # 1. INSERT signup_logs
            await conn.execute(
                insert(signup_logs).values(
                    snowflake_id=_snowflake_value(has_sf, 4001),
                    ip='198.51.100.7',
                    email='alice@example.test',
                    table_id='42',
                    user_agent='Browser/1.0',
                    headers='{"device_id":"d1"}',
                    registered_at=now,
                    is_reachable='true',
                )
            )

            # 2. SELECT COUNT(1) FROM ip_risk_logs WHERE ip = :ip
            cnt_before = (
                await conn.execute(
                    select(func.count(literal(1)))
                    .select_from(ip_risk)
                    .where(ip_risk.c.ip == bindparam('ip')),
                    {'ip': '198.51.100.7'},
                )
            ).scalar_one()
            assert cnt_before == 0

            # 3. INSERT ip_risk_logs
            await conn.execute(
                insert(ip_risk).values(
                    snowflake_id=_snowflake_value(has_sf, 4002),
                    ip='198.51.100.7',
                    score=12,
                    risk='low',
                    is_datacenter=0,
                    is_vpn=0,
                    is_private_relay=0,
                    is_cloud_provider=0,
                    is_search_engine=0,
                    is_blacklisted_external=0,
                    raw_payload='{"score":12}',
                    created_at=now,
                )
            )
            await conn.execute(
                insert(mail_logs).values(
                    snowflake_id=_snowflake_value(has_sf, 4003),
                    event_type='email.bounced',
                    created_at=now,
                    email_id='em-bounce-1',
                    **{
                        'from': 'noreply@example.test',
                        'to': ['bounce@example.test'],
                    },
                    subject='Notice',
                    data_created_at=now,
                    raw_payload='{}',
                    related_user_id=42,
                )
            )

        async with engine.connect() as conn:
            cnt_after = (
                await conn.execute(
                    select(func.count(literal(1)))
                    .select_from(ip_risk)
                    .where(ip_risk.c.ip == bindparam('ip')),
                    {'ip': '198.51.100.7'},
                )
            ).scalar_one()
            assert cnt_after == 1

            # 4. check_email_bounced: has(to, :email)
            q_bounce = (
                select(func.count().label('bounce_count'))
                .select_from(mail_logs)
                .where(
                    mail_logs.c.event_type == 'email.bounced',
                    func.has(mail_logs.c['to'], bindparam('email')),
                )
            )
            assert (
                await conn.execute(q_bounce, {'email': 'bounce@example.test'})
            ).scalar_one() == 1
            assert (
                await conn.execute(q_bounce, {'email': 'ok@example.test'})
            ).scalar_one() == 0
    finally:
        await _drop(engine, signup_name)
        await _drop(engine, risk_name)
        await _drop(engine, mail_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_events_dedup_lambda_and_collapse():
    """Simulate audit event writes, Lambda action filter, and collapse."""
    table_name = _table_name('audit_events')
    meta = MetaData()
    events = Table(
        table_name,
        meta,
        Column('event_id', ch_types.UUID),
        Column('team_id', ch_types.UInt64),
        Column('event_time', ch_types.DateTime64(3, 'UTC')),
        Column('request_id', ch_types.String),
        Column('actor_type', ch_types.String),
        Column('actor_id', ch_types.String),
        Column('actor_display_name', ch_types.String),
        Column('credential_id', ch_types.Nullable(ch_types.UInt64)),
        Column('credential_type', ch_types.String),
        Column('credential_source', ch_types.String),
        Column('credential_name', ch_types.String),
        Column('action', ch_types.String),
        Column('target_type', ch_types.String),
        Column('target_id', ch_types.String),
        Column('target_name', ch_types.String),
        Column('outcome', ch_types.String),
        Column('change_summary', ch_types.String),
        Column('ip', ch_types.String),
        Column('user_agent', ch_types.String),
        engines.MergeTree(order_by=('team_id', 'event_time', 'event_id')),
    )
    engine = _engine()
    try:
        t1 = _utc_naive(2026, 6, 5, 10, 0, 1)
        t2 = _utc_naive(2026, 6, 5, 10, 0, 2)
        t3 = _utc_naive(2026, 6, 5, 10, 0, 3)

        def _ev(
            eid: str, ts: datetime, action: str, target_id: str
        ) -> dict[str, Any]:
            return {
                'event_id': eid,
                'team_id': 77,
                'event_time': ts,
                'request_id': f'req-{eid[-4:]}',
                'actor_type': 'user',
                'actor_id': 'u-1',
                'actor_display_name': 'Alice',
                'credential_id': 9,
                'credential_type': 'api_key',
                'credential_source': 'header',
                'credential_name': 'ci-key',
                'action': action,
                'target_type': 'route',
                'target_id': target_id,
                'target_name': target_id,
                'outcome': 'denied' if action in _DENIAL_ACTIONS else 'ok',
                'change_summary': '',
                'ip': '203.0.113.77',
                'user_agent': 'CLI/1.0',
            }

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            has_dedup_token = await _has_setting(
                conn, 'insert_deduplication_token'
            )
            # async_insert=0 + insert_deduplication_token (CH 22.8+)
            for payload in [
                _ev(_uuid(1), t1, 'api_key.created', 'k1'),
                _ev(_uuid(2), t2, 'authz.scope_denied', 'r1'),
                _ev(_uuid(3), t3, 'authz.scope_denied', 'r1'),
            ]:
                insert_settings = {'async_insert': 0}
                if has_dedup_token:
                    insert_settings['insert_deduplication_token'] = (
                        payload['event_id']
                    )
                await conn.execute(
                    insert(events).values(**payload).settings(**insert_settings)
                )

        cols = [
            events.c.event_id,
            events.c.event_time,
            events.c.request_id,
            events.c.actor_type,
            events.c.actor_id,
            events.c.actor_display_name,
            events.c.credential_id,
            events.c.credential_type,
            events.c.action,
            events.c.target_type,
            events.c.target_id,
            events.c.target_name,
            events.c.outcome,
            events.c.change_summary,
        ]

        async with engine.connect() as conn:
            # Non-collapsed: Lambda prefix/exact matcher + cursor
            action_match = func.arrayExists(
                Lambda(
                    lambda wanted: func.if_(
                        func.endsWith(wanted, '.'),
                        func.startsWith(events.c.action, wanted),
                        events.c.action == wanted,
                    )
                ),
                func.splitByChar(',', bindparam('actions')),
            )
            q_raw = (
                select(*cols, literal(1).label('occurrences'))
                .where(
                    events.c.team_id == bindparam('team_id'),
                    action_match,
                    events.c.event_time
                    >= func.toDateTime64(bindparam('since'), 3, 'UTC'),
                    tuple_(events.c.event_time, events.c.event_id)
                    < tuple_(
                        func.fromUnixTimestamp64Milli(
                            func.toInt64(bindparam('after_ms')), 'UTC'
                        ),
                        func.toUUID(bindparam('after_id')),
                    ),
                )
                .order_by(events.c.event_time.desc(), events.c.event_id.desc())
                .limit(bindparam('limit'))
            )
            after_ms = int(t3.replace(tzinfo=timezone.utc).timestamp() * 1000)
            raw_rows = (
                await conn.execute(
                    q_raw,
                    {
                        'team_id': 77,
                        'actions': 'api_key.,authz.scope_denied',
                        'since': _ch_ms(_utc_naive(2026, 6, 5, 9, 0, 0)),
                        'after_ms': after_ms,
                        'after_id': _uuid(3),
                        'limit': 10,
                    },
                )
            ).fetchall()
            assert [str(r.event_id) for r in raw_rows] == [_uuid(2), _uuid(1)]

            # Collapsed denials: filter team_id in a CTE before count() OVER +
            # LIMIT 1 BY to avoid CH 23.8 old-analyzer column pruning (Code 10).
            filtered = (
                select(*cols)
                .where(events.c.team_id == bindparam('team_id'))
                .cte('filtered_audit')
            )
            group_key = func.if_(
                filtered.c.action.in_(_DENIAL_ACTIONS),
                func.concat(
                    'denial|',
                    func.toString(func.ifNull(filtered.c.credential_id, 0)),
                    '|',
                    filtered.c.action,
                    '|',
                    filtered.c.target_id,
                ),
                func.concat('event|', func.toString(filtered.c.event_id)),
            )
            inner = (
                select(
                    *[filtered.c[c.name] for c in cols],
                    func.count()
                    .over(partition_by=group_key)
                    .label('occurrences'),
                )
                .order_by(
                    filtered.c.event_time.desc(), filtered.c.event_id.desc()
                )
                .limit_by([group_key], limit=1)
                .subquery('collapsed')
            )
            q_collapsed = (
                select(
                    *[inner.c[c.name] for c in cols],
                    inner.c.occurrences,
                )
                .order_by(inner.c.event_time.desc(), inner.c.event_id.desc())
                .limit(bindparam('limit'))
            )
            collapsed = (
                await conn.execute(q_collapsed, {'team_id': 77, 'limit': 10})
            ).fetchall()
            assert [
                (str(r.event_id), r.action, int(r.occurrences))
                for r in collapsed
            ] == [
                (_uuid(3), 'authz.scope_denied', 2),
                (_uuid(1), 'api_key.created', 1),
            ]
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_webhook_deliveries_repositories():
    """Simulate webhook delivery inserts, lookups, paging, and stats."""
    table_name = _table_name('webhook_deliveries')
    meta = MetaData()
    deliveries = Table(
        table_name,
        meta,
        Column('snowflake_id', ch_types.UInt64),
        Column('webhook_id', ch_types.UInt64),
        Column('team_id', ch_types.UInt64),
        Column('event_id', ch_types.String),
        Column('event_type', ch_types.String),
        Column('status', ch_types.String),
        Column('attempts', ch_types.UInt8),
        Column('request_url', ch_types.String),
        Column('request_body', ch_types.String),
        Column('response_status', ch_types.UInt16),
        Column('response_body', ch_types.String),
        Column('error_message', ch_types.String),
        Column('error_category', ch_types.String),
        Column('duration_ms', ch_types.UInt32),
        Column('created_at', ch_types.DateTime64(3)),
        Column('delivered_at', ch_types.Nullable(ch_types.DateTime64(3))),
        Column('original_event_id', ch_types.String),
        engines.MergeTree(order_by=('team_id', 'webhook_id', 'created_at')),
    )
    engine = _engine()
    try:
        t1 = _utc_naive(2026, 6, 6, 10, 0, 0)
        t2 = _utc_naive(2026, 6, 6, 10, 1, 0)
        async_opts = {
            'settings': {'async_insert': 1, 'wait_for_async_insert': 1}
        }
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(deliveries).values(
                    snowflake_id=5001,
                    webhook_id=11,
                    team_id=22,
                    event_id='ev-1',
                    event_type='job.completed',
                    status='success',
                    attempts=1,
                    request_url='https://example.test/hook',
                    request_body='{}',
                    response_status=200,
                    response_body='ok',
                    error_message='',
                    error_category='',
                    duration_ms=85,
                    created_at=t1,
                    delivered_at=t1,
                    original_event_id='',
                ),
                execution_options=async_opts,
            )
            await conn.execute(
                insert(deliveries).values(
                    snowflake_id=5002,
                    webhook_id=11,
                    team_id=22,
                    event_id='ev-2',
                    event_type='job.failed',
                    status='failed',
                    attempts=3,
                    request_url='https://example.test/hook',
                    request_body='{}',
                    response_status=502,
                    response_body='bad gw',
                    error_message='upstream error',
                    error_category='http_5xx',
                    duration_ms=410,
                    created_at=t2,
                    delivered_at=None,
                    original_event_id='ev-1',
                ),
                execution_options=async_opts,
            )

        async with engine.connect() as conn:
            # Workspace and admin list_deliveries
            q_list = (
                select(
                    deliveries.c.snowflake_id,
                    deliveries.c.event_id,
                    deliveries.c.event_type,
                    deliveries.c.status,
                    deliveries.c.attempts,
                    deliveries.c.request_url,
                    deliveries.c.response_status,
                    deliveries.c.error_category,
                    deliveries.c.created_at,
                    deliveries.c.delivered_at,
                    deliveries.c.original_event_id,
                )
                .where(
                    deliveries.c.webhook_id == bindparam('webhook_id'),
                    deliveries.c.team_id == bindparam('team_id'),
                )
                .order_by(
                    deliveries.c.created_at.desc(),
                    deliveries.c.snowflake_id.desc(),
                )
                .limit(bindparam('limit'))
                .offset(bindparam('offset'))
            )
            listed = (
                await conn.execute(
                    q_list,
                    {
                        'webhook_id': 11,
                        'team_id': 22,
                        'limit': 10,
                        'offset': 0,
                    },
                )
            ).fetchall()
            assert [r.event_id for r in listed] == ['ev-2', 'ev-1']

            # get_delivery_by_event_id
            q_one = (
                select(
                    deliveries.c.snowflake_id,
                    deliveries.c.event_id,
                    deliveries.c.event_type,
                    deliveries.c.status,
                    deliveries.c.attempts,
                    deliveries.c.request_url,
                    deliveries.c.request_body,
                    deliveries.c.response_status,
                    deliveries.c.response_body,
                    deliveries.c.error_message,
                    deliveries.c.duration_ms,
                    deliveries.c.created_at,
                    deliveries.c.delivered_at,
                    deliveries.c.original_event_id,
                    deliveries.c.error_category,
                )
                .where(
                    deliveries.c.webhook_id == bindparam('webhook_id'),
                    deliveries.c.team_id == bindparam('team_id'),
                    deliveries.c.event_id == bindparam('event_id'),
                )
                .limit(1)
            )
            one = (
                await conn.execute(
                    q_one,
                    {'webhook_id': 11, 'team_id': 22, 'event_id': 'ev-2'},
                )
            ).fetchone()
            assert one.error_category == 'http_5xx'

            # get_webhook_stats
            q_stats = select(
                func.count().label('total'),
                func.countIf(deliveries.c.status == 'success').label(
                    'success_count'
                ),
                func.countIf(deliveries.c.status == 'failed').label(
                    'failed_count'
                ),
                func.max(deliveries.c.created_at).label('last_delivery_at'),
            ).where(
                deliveries.c.webhook_id == bindparam('webhook_id'),
                deliveries.c.team_id == bindparam('team_id'),
            )
            stats = (
                await conn.execute(q_stats, {'webhook_id': 11, 'team_id': 22})
            ).fetchone()
            assert (
                stats.total,
                stats.success_count,
                stats.failed_count,
                stats.last_delivery_at,
            ) == (2, 1, 1, t2)
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_security_login_failures_and_probe_join():
    """Simulate login failure analytics and external-table probe joins."""
    table_name = _table_name('login_failures')
    meta = MetaData()
    failures = Table(
        table_name,
        meta,
        Column('failed_at', ch_types.DateTime64(3)),
        Column('user_id', ch_types.Nullable(ch_types.UInt64)),
        Column('client_ip', ch_types.String),
        Column('country', ch_types.LowCardinality(ch_types.String)),
        Column('entry_point', ch_types.LowCardinality(ch_types.String)),
        Column('reason', ch_types.LowCardinality(ch_types.String)),
        engines.MergeTree(order_by=('failed_at', 'client_ip')),
    )
    engine = _engine()
    try:
        base = _utc_naive(2026, 6, 7, 10, 0, 0)
        since = base - timedelta(hours=1)
        until = base + timedelta(hours=2)
        async_opts = {
            'settings': {'async_insert': 1, 'wait_for_async_insert': 1}
        }
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            rows = [
                (base, 1, '192.0.2.1', 'US', 'password', 'invalid'),
                (
                    base + timedelta(minutes=2),
                    1,
                    '192.0.2.2',
                    'US',
                    'password',
                    'invalid',
                ),
                (
                    base + timedelta(minutes=15),
                    1,
                    '192.0.2.1',
                    'US',
                    'totp',
                    'expired',
                ),
                (
                    base + timedelta(minutes=3),
                    None,
                    '192.0.2.1',
                    'DE',
                    'password',
                    'unknown_user',
                ),
            ]
            for ts, uid, ip, country, ep, reason in rows:
                await conn.execute(
                    insert(failures).values(
                        failed_at=ts,
                        user_id=uid,
                        client_ip=ip,
                        country=country,
                        entry_point=ep,
                        reason=reason,
                    ),
                    execution_options=async_opts,
                )

        def _range():
            return and_(
                failures.c.failed_at >= bindparam('since'),
                failures.c.failed_at < bindparam('until'),
            )

        bounds = {'since': since, 'until': until}
        async with engine.connect() as conn:
            # Totals
            q_tot = (
                select(
                    func.count(),
                    func.uniqExact(failures.c.client_ip),
                    func.uniqExact(failures.c.user_id),
                )
                .where(_range())
                .settings(max_execution_time=10)
            )
            assert tuple(
                (await conn.execute(q_tot, bounds)).fetchone()
            ) == (4, 2, 1)

            # Breakdown
            q_brk = (
                select(
                    failures.c.entry_point,
                    failures.c.reason,
                    func.count().label('failures'),
                )
                .where(_range())
                .group_by(failures.c.entry_point, failures.c.reason)
                .order_by(
                    literal_column('failures').desc(),
                    failures.c.entry_point,
                    failures.c.reason,
                )
                .limit(100)
                .settings(max_execution_time=10)
            )
            brk = (await conn.execute(q_brk, bounds)).fetchall()
            assert brk[0] == ('password', 'invalid', 2)

            # Series (toStartOfTenMinutes)
            bucket = func.toStartOfTenMinutes(failures.c.failed_at).label(
                'bucket'
            )
            q_ser = (
                select(bucket, func.count())
                .where(_range())
                .group_by(literal_column('bucket'))
                .order_by(literal_column('bucket'))
                .settings(max_execution_time=10)
            )
            series = (await conn.execute(q_ser, bounds)).fetchall()
            assert [int(r[1]) for r in series] == [3, 1]

            # Account login failures: uniqExactState / uniqExactMerge subquery
            inner = (
                select(
                    failures.c.user_id,
                    func.toStartOfTenMinutes(failures.c.failed_at).label(
                        'bucket'
                    ),
                    func.count().label('bucket_failures'),
                    func.uniqExactState(failures.c.client_ip).label(
                        'addresses'
                    ),
                    func.min(failures.c.failed_at).label('first_at'),
                    func.max(failures.c.failed_at).label('last_at'),
                )
                .where(_range(), failures.c.user_id.is_not(None))
                .group_by(failures.c.user_id, literal_column('bucket'))
                .subquery('per_bucket')
            )
            peak_expr = func.max(inner.c.bucket_failures)
            q_acct = (
                select(
                    inner.c.user_id,
                    func.sum(inner.c.bucket_failures).label('failures'),
                    peak_expr.label('peak'),
                    func.uniqExactMerge(inner.c.addresses),
                    func.min(inner.c.first_at),
                    func.max(inner.c.last_at),
                )
                .group_by(inner.c.user_id)
                .order_by(
                    (peak_expr >= bindparam('peak_threshold')).desc(),
                    literal_column('failures').desc(),
                    inner.c.user_id,
                )
                .limit(bindparam('limit'))
                .settings(max_execution_time=10)
            )
            acct_rows = (
                await conn.execute(
                    q_acct, {**bounds, 'peak_threshold': 2, 'limit': 10}
                )
            ).fetchall()
            assert (
                acct_rows[0][0],
                int(acct_rows[0][1]),
                int(acct_rows[0][2]),
                int(acct_rows[0][3]),
            ) == (1, 3, 2, 2)

            # Address login failures
            q_addr = (
                select(
                    failures.c.client_ip,
                    func.count().label('failures'),
                    func.uniqExact(failures.c.user_id),
                    func.min(failures.c.failed_at),
                    func.max(failures.c.failed_at),
                )
                .where(_range())
                .group_by(failures.c.client_ip)
                .order_by(
                    literal_column('failures').desc(), failures.c.client_ip
                )
                .limit(bindparam('limit'))
                .settings(max_execution_time=10)
            )
            addr_rows = (
                await conn.execute(q_addr, {**bounds, 'limit': 10})
            ).fetchall()
            assert addr_rows[0][0] == '192.0.2.1' and int(addr_rows[0][1]) == 3

            # Accounts & addresses meeting min_failures
            q_accts_min = (
                select(failures.c.user_id)
                .where(_range(), failures.c.user_id.is_not(None))
                .group_by(failures.c.user_id)
                .having(func.count() >= bindparam('min_failures'))
                .order_by(func.count().desc(), failures.c.user_id)
                .limit(bindparam('limit'))
                .settings(max_execution_time=10)
            )
            assert (
                await conn.execute(
                    q_accts_min, {**bounds, 'min_failures': 3, 'limit': 10}
                )
            ).scalars().all() == [1]

            q_addrs_min = (
                select(failures.c.client_ip)
                .where(_range())
                .group_by(failures.c.client_ip)
                .having(func.count() >= bindparam('min_failures'))
                .order_by(func.count().desc(), failures.c.client_ip)
                .limit(bindparam('limit'))
                .settings(max_execution_time=10)
            )
            assert (
                await conn.execute(
                    q_addrs_min, {**bounds, 'min_failures': 2, 'limit': 10}
                )
            ).scalars().all() == ['192.0.2.1']

            # External table INNER JOIN probes (account + address)
            signed_in_ms = int(
                (base + timedelta(minutes=30))
                .replace(tzinfo=timezone.utc)
                .timestamp()
                * 1000
            )
            probes = external_table(
                'sign_in_probes',
                Column('idx', ch_types.UInt32),
                Column('user_id', ch_types.UInt64),
                Column('client_ip', ch_types.String),
                Column('signed_in_ms', ch_types.Int64),
                data=[
                    (0, 1, '192.0.2.1', signed_in_ms),
                    (1, 99, '192.0.2.1', signed_in_ms),
                ],
            )
            f_ms = func.toUnixTimestamp64Milli(failures.c.failed_at)
            lookback_ms = 24 * 3_600_000

            q_acct_probes = (
                select(probes.c.idx, func.count())
                .select_from(
                    failures.join(
                        probes, failures.c.user_id == probes.c.user_id
                    )
                )
                .where(
                    _range(),
                    f_ms < probes.c.signed_in_ms,
                    f_ms >= probes.c.signed_in_ms - bindparam('lookback_ms'),
                )
                .group_by(probes.c.idx)
                .settings(max_execution_time=10)
            )
            acct_probe_map = {
                int(i): int(c)
                for i, c in (
                    await conn.execute(
                        q_acct_probes, {**bounds, 'lookback_ms': lookback_ms}
                    )
                ).fetchall()
            }
            assert acct_probe_map == {0: 3}

            q_addr_probes = (
                select(probes.c.idx, func.count())
                .select_from(
                    failures.join(
                        probes, failures.c.client_ip == probes.c.client_ip
                    )
                )
                .where(
                    _range(),
                    f_ms < probes.c.signed_in_ms,
                    f_ms >= probes.c.signed_in_ms - bindparam('lookback_ms'),
                    or_(
                        failures.c.user_id.is_(None),
                        failures.c.user_id != probes.c.user_id,
                    ),
                )
                .group_by(probes.c.idx)
                .settings(max_execution_time=10)
            )
            addr_probe_map = {
                int(i): int(c)
                for i, c in (
                    await conn.execute(
                        q_addr_probes, {**bounds, 'lookback_ms': lookback_ms}
                    )
                ).fetchall()
            }
            assert addr_probe_map == {0: 1, 1: 3}
    finally:
        await _drop(engine, table_name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_security_6table_union_all_timeline():
    """Simulate the 6-branch UNION ALL security timeline with cursor/Lambda."""
    act_name = _table_name('tl_activity')
    sig_name = _table_name('tl_signup')
    bill_name = _table_name('tl_billing')
    rst_name = _table_name('tl_reset')
    mail_name = _table_name('tl_mail')
    meta = MetaData()
    activity = _build_activity_table(act_name, meta)
    signup = _build_signup_log_table(sig_name, meta)
    billing = Table(
        bill_name,
        meta,
        Column('id', ch_types.UInt64),
        Column('type', ch_types.String),
        Column('created_at', ch_types.DateTime64(3)),
        Column('related_user_id', ch_types.Nullable(ch_types.UInt64)),
        Column('actor_user_id', ch_types.Nullable(ch_types.UInt64)),
        engines.MergeTree(order_by=('created_at', 'id')),
    )
    resets = Table(
        rst_name,
        meta,
        Column('id', ch_types.UInt64),
        Column('actor_user_id', ch_types.UInt64),
        Column('reason', ch_types.String),
        Column('reset_at', ch_types.DateTime64(3)),
        engines.MergeTree(order_by=('reset_at', 'id')),
    )
    mail = _build_mail_log_table(mail_name, meta)
    engine = _engine()
    try:
        t_since = _utc_naive(2026, 6, 8, 9, 0, 0)
        t1 = _utc_naive(2026, 6, 8, 10, 0, 0)
        t2 = _utc_naive(2026, 6, 8, 10, 1, 0)
        t3 = _utc_naive(2026, 6, 8, 10, 5, 0)
        t4 = _utc_naive(2026, 6, 8, 10, 10, 0)
        t5 = _utc_naive(2026, 6, 8, 10, 15, 0)
        t6 = _utc_naive(2026, 6, 8, 10, 20, 0)
        t_before = _utc_naive(2026, 6, 8, 11, 0, 0)

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(activity),
                [
                    {
                        'snowflake_id': 1,
                        'trace_id': 'tr1',
                        'user_id': 42,
                        'team_id': 7,
                        'auth_method': 'session',
                        'ip_address': '203.0.113.1',
                        'request_path': '/api/v1/nodes',
                        'http_method': 'GET',
                        'response_code': 200,
                        'request_time': t1,
                        'user_agent': 'Web',
                        'region_country': 'US',
                        'origin_page': '/dashboard',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': 'd1',
                        'fingerprint_hash': 'f1',
                    },
                    {
                        'snowflake_id': 2,
                        'trace_id': 'tr2',
                        'user_id': 42,
                        'team_id': 7,
                        'auth_method': 'session',
                        'ip_address': '203.0.113.1',
                        'request_path': '/api/v1/keys',
                        'http_method': 'POST',
                        'response_code': 201,
                        'request_time': t2,
                        'user_agent': 'Web',
                        'region_country': 'US',
                        'origin_page': '/dashboard',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': 'd1',
                        'fingerprint_hash': 'f1',
                    },
                    {
                        'snowflake_id': 3,
                        'trace_id': 'tr3',
                        'user_id': 42,
                        'team_id': 7,
                        'auth_method': 'api_token',
                        'ip_address': '203.0.113.1',
                        'request_path': '/api/v1/cli',
                        'http_method': 'GET',
                        'response_code': 200,
                        'request_time': t3,
                        'user_agent': 'CLI',
                        'region_country': 'US',
                        'origin_page': '',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': '',
                        'fingerprint_hash': '',
                    },
                ],
            )
            await conn.execute(
                insert(signup),
                [
                    {
                        'snowflake_id': 10,
                        'ip': '203.0.113.1',
                        'email': 'alice@example.test',
                        'table_id': '42',
                        'user_agent': 'Web',
                        'headers': '{}',
                        'registered_at': t4,
                        'is_reachable': 'true',
                    }
                ],
            )
            await conn.execute(
                insert(billing),
                [
                    {
                        'id': 20,
                        'type': 'charge.failed',
                        'created_at': t5,
                        'related_user_id': 99,
                        'actor_user_id': 42,
                    }
                ],
            )
            await conn.execute(
                insert(resets),
                [
                    {
                        'id': 30,
                        'actor_user_id': 42,
                        'reason': 'manual_review',
                        'reset_at': t6,
                    }
                ],
            )
            await conn.execute(
                insert(mail).values(
                    snowflake_id=40,
                    event_type='email.delivered',
                    created_at=t6 + timedelta(seconds=10),
                    email_id='em-tl-1',
                    **{
                        'from': 'noreply@example.test',
                        'to': ['Alice@Example.Test'],
                    },
                    subject='Alert',
                    data_created_at=t6 + timedelta(seconds=10),
                    raw_payload=json.dumps(
                        {
                            'data': {
                                'tags': {
                                    'topic': 'security',
                                    'template': 'alert',
                                    'campaign': 'sec',
                                }
                            }
                        }
                    ),
                    related_user_id=None,
                )
            )

        empty_str_arr = func.emptyArrayString()
        empty_u16_arr = func.emptyArrayUInt16()
        null_u64 = cast(literal(None), ch_types.Nullable(ch_types.UInt64))
        null_str = cast(literal(None), ch_types.Nullable(ch_types.String))
        before_dt64 = func.toDateTime64(bindparam('before_iso'), 3)
        bucket_col = func.intDiv(
            func.toUnixTimestamp(activity.c.request_time), 300
        )

        def _empty_email_cols() -> list[Any]:
            return [
                null_str.label('email_id'),
                empty_str_arr.label('email_to'),
                null_str.label('email_subject'),
                null_str.label('email_topic'),
                null_str.label('email_template'),
                null_str.label('email_campaign'),
            ]

        act_collapsed = (
            select(
                literal('activity').label('kind'),
                func.min(func.toDateTime64(activity.c.request_time, 3)).label(
                    'event_at'
                ),
                func.any(activity.c.ip_address).label('ip'),
                func.any(activity.c.region_country).label('country'),
                activity.c.origin_page.label('page'),
                func.count().label('event_count'),
                func.arrayDistinct(
                    func.groupArray(activity.c.request_path)
                ).label('paths'),
                func.arrayDistinct(
                    func.groupArray(func.toString(activity.c.http_method))
                ).label('methods'),
                func.max(activity.c.response_code).label('max_status'),
                func.groupArray(activity.c.request_path).label(
                    'request_paths'
                ),
                func.groupArray(func.toString(activity.c.http_method)).label(
                    'request_methods'
                ),
                func.groupArray(activity.c.response_code).label(
                    'request_statuses'
                ),
                func.groupArray(activity.c.user_agent).label(
                    'request_user_agents'
                ),
                activity.c.team_id.label('team_id'),
                *_empty_email_cols(),
            )
            .where(
                activity.c.user_id == bindparam('user_id'),
                activity.c.request_time >= bindparam('since'),
                activity.c.request_time < before_dt64,
                activity.c.origin_page != '',
            )
            .group_by(activity.c.origin_page, activity.c.team_id, bucket_col)
        )

        act_plain = select(
            literal('activity').label('kind'),
            func.toDateTime64(activity.c.request_time, 3).label('event_at'),
            activity.c.ip_address.label('ip'),
            activity.c.region_country.label('country'),
            literal('').label('page'),
            literal(1).label('event_count'),
            func.array(activity.c.request_path).label('paths'),
            func.array(func.toString(activity.c.http_method)).label('methods'),
            activity.c.response_code.label('max_status'),
            func.array(activity.c.request_path).label('request_paths'),
            func.array(func.toString(activity.c.http_method)).label(
                'request_methods'
            ),
            func.array(activity.c.response_code).label('request_statuses'),
            func.array(activity.c.user_agent).label('request_user_agents'),
            activity.c.team_id.label('team_id'),
            *_empty_email_cols(),
        ).where(
            activity.c.user_id == bindparam('user_id'),
            activity.c.request_time >= bindparam('since'),
            activity.c.request_time < before_dt64,
            activity.c.origin_page == '',
        )

        reg_branch = select(
            literal('register').label('kind'),
            func.toDateTime64(signup.c.registered_at, 3).label('event_at'),
            signup.c.ip.label('ip'),
            literal('').label('country'),
            literal('').label('page'),
            literal(1).label('event_count'),
            empty_str_arr.label('paths'),
            empty_str_arr.label('methods'),
            cast(literal(0), ch_types.UInt16).label('max_status'),
            empty_str_arr.label('request_paths'),
            empty_str_arr.label('request_methods'),
            empty_u16_arr.label('request_statuses'),
            empty_str_arr.label('request_user_agents'),
            null_u64.label('team_id'),
            *_empty_email_cols(),
        ).where(
            signup.c.table_id == bindparam('user_id_str'),
            signup.c.registered_at >= bindparam('since'),
            signup.c.registered_at
            < func.parseDateTimeBestEffort(bindparam('before_iso')),
        )

        bill_branch = select(
            literal('billing_webhook').label('kind'),
            func.toDateTime64(billing.c.created_at, 3).label('event_at'),
            literal('').label('ip'),
            literal('').label('country'),
            billing.c.type.label('page'),
            literal(1).label('event_count'),
            empty_str_arr.label('paths'),
            empty_str_arr.label('methods'),
            cast(literal(0), ch_types.UInt16).label('max_status'),
            empty_str_arr.label('request_paths'),
            empty_str_arr.label('request_methods'),
            empty_u16_arr.label('request_statuses'),
            empty_str_arr.label('request_user_agents'),
            null_u64.label('team_id'),
            *_empty_email_cols(),
        ).where(
            or_(
                billing.c.related_user_id == bindparam('user_id'),
                billing.c.actor_user_id == bindparam('user_id'),
            ),
            billing.c.created_at >= bindparam('since'),
            billing.c.created_at < before_dt64,
        )

        rst_branch = select(
            literal('admission_reset').label('kind'),
            func.toDateTime64(resets.c.reset_at, 3).label('event_at'),
            literal('').label('ip'),
            literal('').label('country'),
            resets.c.reason.label('page'),
            literal(1).label('event_count'),
            empty_str_arr.label('paths'),
            empty_str_arr.label('methods'),
            cast(literal(0), ch_types.UInt16).label('max_status'),
            empty_str_arr.label('request_paths'),
            empty_str_arr.label('request_methods'),
            empty_u16_arr.label('request_statuses'),
            empty_str_arr.label('request_user_agents'),
            null_u64.label('team_id'),
            *_empty_email_cols(),
        ).where(
            resets.c.actor_user_id == bindparam('user_id'),
            resets.c.reset_at >= bindparam('since'),
            resets.c.reset_at < before_dt64,
        )

        mail_branch = select(
            bindparam('mail_kind').label('kind'),
            func.toDateTime64(mail.c.created_at, 3).label('event_at'),
            literal('').label('ip'),
            literal('').label('country'),
            mail.c.event_type.label('page'),
            literal(1).label('event_count'),
            empty_str_arr.label('paths'),
            empty_str_arr.label('methods'),
            cast(literal(0), ch_types.UInt16).label('max_status'),
            empty_str_arr.label('request_paths'),
            empty_str_arr.label('request_methods'),
            empty_u16_arr.label('request_statuses'),
            empty_str_arr.label('request_user_agents'),
            null_u64.label('team_id'),
            mail.c.email_id.label('email_id'),
            mail.c['to'].label('email_to'),
            mail.c.subject.label('email_subject'),
            _extract_tag_expr(mail.c.raw_payload, 'topic').label(
                'email_topic'
            ),
            _extract_tag_expr(mail.c.raw_payload, 'template').label(
                'email_template'
            ),
            _extract_tag_expr(mail.c.raw_payload, 'campaign').label(
                'email_campaign'
            ),
        ).where(
            or_(
                mail.c.related_user_id == bindparam('user_id'),
                and_(
                    mail.c.related_user_id.is_(None),
                    func.arrayExists(
                        Lambda(
                            lambda recipient: func.lowerUTF8(recipient)
                            == func.lowerUTF8(bindparam('user_email'))
                        ),
                        mail.c['to'],
                    ),
                ),
            ),
            mail.c.created_at >= func.toDateTime64(bindparam('mail_since'), 3),
            mail.c.created_at < before_dt64,
        )

        timeline_subq = union_all(
            act_collapsed,
            act_plain,
            reg_branch,
            bill_branch,
            rst_branch,
            mail_branch,
        ).subquery('timeline')
        q_timeline = (
            select(timeline_subq)
            .order_by(timeline_subq.c.event_at.desc())
            .limit(bindparam('limit'))
            .settings(max_execution_time=10)
        )

        async with engine.connect() as conn:
            tl_rows = (
                await conn.execute(
                    q_timeline,
                    {
                        'user_id': 42,
                        'user_id_str': '42',
                        'since': t_since,
                        'before_iso': t_before.isoformat(),
                        'mail_kind': 'email',
                        'mail_since': t_since.isoformat(),
                        'user_email': 'alice@example.test',
                        'limit': 20,
                    },
                )
            ).fetchall()
            assert [r.kind for r in tl_rows] == [
                'email',
                'admission_reset',
                'billing_webhook',
                'register',
                'activity',
                'activity',
            ]
            assert tl_rows[0].email_topic == 'security'
            assert tl_rows[-1].event_count == 2

            # Activity-only branch with method_scope external_table + uri_q
            method_scope = external_table(
                'method_scope',
                Column('method', ch_types.String),
                data=[('POST',)],
            )
            q_filtered = (
                select(activity.c.request_path)
                .where(
                    activity.c.user_id == bindparam('user_id'),
                    func.toString(activity.c.http_method).in_(
                        select(method_scope.c.method)
                    ),
                    func.positionCaseInsensitive(
                        activity.c.request_path, bindparam('uri_q')
                    )
                    > 0,
                )
                .settings(max_execution_time=10)
            )
            filt_rows = (
                await conn.execute(
                    q_filtered, {'user_id': 42, 'uri_q': 'KEYS'}
                )
            ).scalars().all()
            assert filt_rows == ['/api/v1/keys']
    finally:
        for name in (act_name, sig_name, bill_name, rst_name, mail_name):
            await _drop(engine, name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_security_registrations_anomalies_and_activity_explorer():
    """Simulate signup cohort, geo-jumps, night bursts, and explorer."""
    sig_name = _table_name('sec_signups')
    act_name = _table_name('sec_activity')
    meta = MetaData()
    signup = _build_signup_log_table(sig_name, meta)
    activity = _build_activity_table(act_name, meta)
    engine = _engine()
    try:
        t_day = _utc_naive(2026, 6, 9, 23, 0, 0)
        t_day2 = _utc_naive(2026, 6, 9, 23, 1, 0)
        t_day3 = _utc_naive(2026, 6, 9, 23, 2, 0)
        since = _utc_naive(2026, 6, 9, 0, 0, 0)
        until = _utc_naive(2026, 6, 10, 23, 59, 59)

        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            await conn.execute(
                insert(signup),
                [
                    {
                        'snowflake_id': 1,
                        'ip': '198.51.100.1',
                        'email': 'u1@example.test',
                        'table_id': '1',
                        'user_agent': 'UA1',
                        'headers': '{}',
                        'registered_at': t_day,
                        'is_reachable': 'true',
                    },
                    {
                        'snowflake_id': 2,
                        'ip': '198.51.100.1',
                        'email': 'u2@example.test',
                        'table_id': '2',
                        'user_agent': 'UA2',
                        'headers': '{}',
                        'registered_at': t_day2,
                        'is_reachable': 'true',
                    },
                    {
                        'snowflake_id': 3,
                        'ip': '198.51.100.1',
                        'email': 'u3@example.test',
                        'table_id': '3',
                        'user_agent': 'UA3',
                        'headers': '{}',
                        'registered_at': t_day3,
                        'is_reachable': 'true',
                    },
                ],
            )
            await conn.execute(
                insert(activity),
                [
                    {
                        'snowflake_id': 11,
                        'trace_id': 'g1',
                        'user_id': 50,
                        'team_id': 5,
                        'auth_method': 'session',
                        'ip_address': '203.0.113.10',
                        'request_path': '/api/v1/workspaces',
                        'http_method': 'GET',
                        'response_code': 200,
                        'request_time': t_day,
                        'user_agent': 'Web/1',
                        'region_country': 'US',
                        'origin_page': '/home',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': 'd1',
                        'fingerprint_hash': 'f1',
                    },
                    {
                        'snowflake_id': 12,
                        'trace_id': 'g2',
                        'user_id': 50,
                        'team_id': 5,
                        'auth_method': 'session',
                        'ip_address': '198.51.100.99',
                        'request_path': '/api/v1/nodes',
                        'http_method': 'POST',
                        'response_code': 201,
                        'request_time': t_day + timedelta(minutes=2),
                        'user_agent': 'Web/1',
                        'region_country': 'JP',
                        'origin_page': '/nodes',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': 'd1',
                        'fingerprint_hash': 'f1',
                    },
                    {
                        'snowflake_id': 13,
                        'trace_id': 'g3',
                        'user_id': 50,
                        'team_id': 5,
                        'auth_method': 'session',
                        'ip_address': '198.51.100.99',
                        'request_path': '/api/v1/nodes/n1/apps',
                        'http_method': 'GET',
                        'response_code': 200,
                        'request_time': t_day + timedelta(minutes=3),
                        'user_agent': 'Web/1',
                        'region_country': 'JP',
                        'origin_page': '/billing',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': 'd1',
                        'fingerprint_hash': 'f1',
                    },
                    {
                        'snowflake_id': 14,
                        'trace_id': 'g4',
                        'user_id': 0,
                        'team_id': 5,
                        'auth_method': 'none',
                        'ip_address': '192.0.2.50',
                        'request_path': '/api/admin/users',
                        'http_method': 'GET',
                        'response_code': 401,
                        'request_time': t_day + timedelta(minutes=4),
                        'user_agent': 'Scanner/1',
                        'region_country': 'NL',
                        'origin_page': '',
                        'credential_source': '',
                        'credential_name': '',
                        'authz_permissions': [],
                        'device_id': '',
                        'fingerprint_hash': '',
                    },
                ],
            )

        async with engine.connect() as conn:
            # fetch_ip_registrations
            ip_regs = (
                await conn.execute(
                    select(
                        signup.c.email,
                        signup.c.table_id,
                        signup.c.user_agent,
                        signup.c.registered_at,
                    )
                    .where(signup.c.ip == bindparam('ip'))
                    .order_by(signup.c.registered_at.desc())
                    .limit(100),
                    {'ip': '198.51.100.1'},
                )
            ).fetchall()
            assert [r.email for r in ip_regs] == [
                'u3@example.test',
                'u2@example.test',
                'u1@example.test',
            ]

            # fetch_register_seed
            seed = (
                await conn.execute(
                    select(signup.c.email, signup.c.ip, signup.c.user_agent)
                    .where(signup.c.email == bindparam('email'))
                    .order_by(signup.c.registered_at.desc())
                    .limit(1),
                    {'email': 'u2@example.test'},
                )
            ).fetchone()
            assert tuple(seed) == ('u2@example.test', '198.51.100.1', 'UA2')

            # fetch_cohort_by_ip
            cohort = (
                await conn.execute(
                    select(
                        signup.c.email,
                        signup.c.table_id,
                        signup.c.ip,
                        signup.c.user_agent,
                        signup.c.registered_at,
                    )
                    .where(
                        signup.c.ip == bindparam('ip'),
                        signup.c.email != bindparam('exclude_email'),
                    )
                    .order_by(signup.c.registered_at.desc())
                    .limit(bindparam('limit')),
                    {
                        'ip': '198.51.100.1',
                        'exclude_email': 'u2@example.test',
                        'limit': 100,
                    },
                )
            ).fetchall()
            assert [r.email for r in cohort] == [
                'u3@example.test',
                'u1@example.test',
            ]

            # fetch_rapid_registers
            q_rapid = (
                select(
                    signup.c.ip,
                    func.count().label('n'),
                    func.min(signup.c.registered_at).label('first_at'),
                    func.max(signup.c.registered_at).label('last_at'),
                    func.arraySlice(
                        func.groupArray(signup.c.email), 1, 5
                    ).label('sample_emails'),
                )
                .where(signup.c.registered_at >= bindparam('since'))
                .group_by(signup.c.ip)
                .having(literal_column('n') >= bindparam('min_count'))
                .order_by(literal_column('n').desc())
                .limit(100)
            )
            rapid = (
                await conn.execute(
                    q_rapid, {'since': since, 'min_count': 3}
                )
            ).fetchall()
            assert rapid[0].ip == '198.51.100.1'
            assert int(rapid[0].n) == 3
            assert len(rapid[0].sample_emails) == 3

            # fetch_geo_jumps: lagInFrame OVER (PARTITION BY ...) + dateDiff
            lag_country = func.lagInFrame(activity.c.region_country).over(
                partition_by=activity.c.user_id,
                order_by=activity.c.request_time,
            )
            lag_ip = func.lagInFrame(activity.c.ip_address).over(
                partition_by=activity.c.user_id,
                order_by=activity.c.request_time,
            )
            lag_time = func.lagInFrame(activity.c.request_time).over(
                partition_by=activity.c.user_id,
                order_by=activity.c.request_time,
            )
            geo_sub = (
                select(
                    activity.c.user_id,
                    activity.c.region_country.label('country_to'),
                    lag_country.label('country_from'),
                    activity.c.ip_address.label('ip_to'),
                    lag_ip.label('ip_from'),
                    activity.c.request_time.label('jump_at'),
                    lag_time.label('prev_time'),
                )
                .where(
                    activity.c.request_time >= bindparam('since'),
                    activity.c.region_country != '',
                    activity.c.user_id != 0,
                )
                .subquery('geo')
            )
            elapsed_minutes = func.dateDiff(
                'minute', geo_sub.c.prev_time, geo_sub.c.jump_at
            )
            q_geo = (
                select(
                    geo_sub.c.user_id,
                    geo_sub.c.country_from,
                    geo_sub.c.country_to,
                    geo_sub.c.jump_at,
                    elapsed_minutes.label('elapsed_minutes'),
                )
                .where(
                    geo_sub.c.country_from != '',
                    geo_sub.c.country_from != geo_sub.c.country_to,
                    geo_sub.c.ip_from != '',
                    geo_sub.c.ip_from != geo_sub.c.ip_to,
                    elapsed_minutes <= bindparam('max_minutes'),
                )
                .order_by(geo_sub.c.jump_at.desc())
                .limit(200)
            )
            jumps = (
                await conn.execute(q_geo, {'since': since, 'max_minutes': 30})
            ).fetchall()
            assert [
                (
                    r.user_id,
                    r.country_from,
                    r.country_to,
                    int(r.elapsed_minutes),
                )
                for r in jumps
            ] == [(50, 'US', 'JP', 2)]

            # fetch_night_bursts: wrap-around hour (22..6) + 5-min bucket
            req_hour = func.toHour(activity.c.request_time)
            q_night = (
                select(
                    activity.c.user_id,
                    func.min(activity.c.request_time).label('bucket_at'),
                    func.count().label('request_count'),
                    func.uniqExact(activity.c.origin_page).label(
                        'distinct_pages'
                    ),
                )
                .where(
                    activity.c.request_time >= bindparam('since'),
                    activity.c.origin_page != '',
                    activity.c.user_id != 0,
                    or_(
                        req_hour >= bindparam('h_start'),
                        req_hour < bindparam('h_end'),
                    ),
                )
                .group_by(
                    activity.c.user_id,
                    func.intDiv(
                        func.toUnixTimestamp(activity.c.request_time), 300
                    ),
                )
                .having(
                    literal_column('distinct_pages')
                    >= bindparam('min_distinct_pages')
                )
                .order_by(literal_column('bucket_at').desc())
                .limit(200)
            )
            night = (
                await conn.execute(
                    q_night,
                    {
                        'since': since,
                        'h_start': 22,
                        'h_end': 6,
                        'min_distinct_pages': 3,
                    },
                )
            ).fetchall()
            assert len(night) == 1 and int(night[0].distinct_pages) == 3

            # fetch_user_activity (1): totals
            users_count = func.uniqExactIf(
                activity.c.user_id,
                or_(
                    activity.c.user_id != 0,
                    activity.c.service_account_id.is_(None),
                ),
            )
            shared_where = and_(
                activity.c.request_time >= bindparam('since'),
                activity.c.request_time < bindparam('until'),
                activity.c.user_id != 0,
                activity.c.team_id == bindparam('team_id'),
                activity.c.request_path.notin_(
                    ['/api/admin', '/api/v1/admin']
                ),
                ~func.startsWith(activity.c.request_path, '/api/admin/'),
                ~func.startsWith(activity.c.request_path, '/api/v1/admin/'),
                ~func.match(
                    activity.c.request_path,
                    r'^/api/v1/nodegroups(/[^/]+/apps(/[^/]+/list)?)?/?$',
                ),
                func.toString(activity.c.http_method).in_(
                    bindparam('methods', expanding=True)
                ),
                activity.c.response_code.in_(
                    bindparam('status_codes', expanding=True)
                ),
            )
            exp_params = {
                'since': since,
                'until': until,
                'team_id': 5,
                'methods': ['GET', 'POST'],
                'status_codes': [200, 201],
            }
            totals = (
                await conn.execute(
                    select(
                        func.count().label('total_requests'),
                        users_count.label('affected_users'),
                    ).where(shared_where),
                    exp_params,
                )
            ).fetchone()
            assert (
                int(totals.total_requests),
                int(totals.affected_users),
            ) == (3, 1)

            # fetch_user_activity (2): raw mode with workspace tuple cursor
            q_raw = (
                select(
                    activity.c.request_time,
                    activity.c.snowflake_id,
                    activity.c.user_id,
                    activity.c.team_id,
                    activity.c.ip_address.label('ip'),
                    activity.c.region_country.label('country'),
                    activity.c.user_agent,
                    activity.c.request_path,
                    func.toString(activity.c.http_method).label('http_method'),
                    activity.c.response_code,
                    activity.c.origin_page,
                    activity.c.token_prefix,
                    activity.c.credential_id,
                    activity.c.credential_source,
                    activity.c.credential_name,
                    activity.c.device_id,
                    activity.c.fingerprint_hash,
                )
                .where(
                    shared_where,
                    tuple_(activity.c.request_time, activity.c.snowflake_id)
                    < tuple_(
                        bindparam('cursor_time'),
                        bindparam('cursor_event_id'),
                    ),
                )
                .order_by(
                    activity.c.request_time.desc(),
                    activity.c.snowflake_id.desc(),
                )
                .limit(bindparam('limit'))
            )
            raw_rows = (
                await conn.execute(
                    q_raw,
                    {
                        **exp_params,
                        'cursor_time': t_day + timedelta(minutes=3),
                        'cursor_event_id': 13,
                        'limit': 5,
                    },
                )
            ).fetchall()
            assert [int(r.snowflake_id) for r in raw_rows] == [12, 11]

            # fetch_user_activity (3): aggregate mode w/ arraySlice
            q_agg = (
                select(
                    activity.c.ip_address.label('ip'),
                    func.count().label('event_count'),
                    users_count.label('affected_users'),
                    func.min(activity.c.request_time).label('first_seen'),
                    func.max(activity.c.request_time).label('last_seen'),
                    func.arraySlice(
                        func.groupUniqArray(activity.c.request_path), 1, 5
                    ).label('sample_paths'),
                    func.arraySlice(
                        func.groupUniqArray(
                            func.toString(activity.c.http_method)
                        ),
                        1,
                        5,
                    ).label('sample_methods'),
                    func.arraySlice(
                        func.groupUniqArray(activity.c.region_country), 1, 5
                    ).label('sample_countries'),
                    func.arraySlice(
                        func.groupUniqArray(activity.c.response_code), 1, 5
                    ).label('sample_codes'),
                )
                .where(shared_where)
                .group_by(activity.c.ip_address)
                .having(
                    literal_column('event_count') >= bindparam('min_count'),
                    literal_column('affected_users')
                    >= bindparam('min_affected_users'),
                )
                .order_by(
                    literal_column('event_count').desc(),
                    activity.c.ip_address.asc(),
                )
                .limit(bindparam('limit'))
                .offset(bindparam('offset'))
            )
            agg_rows = (
                await conn.execute(
                    q_agg,
                    {
                        **exp_params,
                        'min_count': 2,
                        'min_affected_users': 1,
                        'limit': 10,
                        'offset': 0,
                    },
                )
            ).fetchall()
            assert len(agg_rows) == 1
            assert agg_rows[0].ip == '198.51.100.99'
            assert int(agg_rows[0].event_count) == 2
    finally:
        await _drop(engine, sig_name)
        await _drop(engine, act_name)
        await engine.dispose()

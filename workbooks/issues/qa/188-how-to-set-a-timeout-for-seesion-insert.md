# Issue #188 how to set a timeout for session insert

- Upstream: https://github.com/xzkostyan/clickhouse-sqlalchemy/issues/188
- Category: 问答
- Priority: low
- Created: 2022-08-08T03:01:03Z
- Updated: 2024-10-25T14:38:00Z
- Author: flyly0755
- Labels: none
- Comments: 1

## 判断
session insert timeout 是连接/driver 参数用法问题。

## 本地 fork 现状
RequestsTransport/native/asynch 都有不同 timeout/settings 路径。

## 建议动作
HTTP 的请求超时用 URL 中的 `timeout` 或 `connect_args={'timeout': ...}`。
Native/asynch 用各自 DSN 的 `connect_timeout`（建连）和
`send_receive_timeout`（收发）；native 不会把 `connect_args` 里的这些值传给驱动。

## Issue 摘要
```python
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from clickhouse_sqlalchemy import make_session

engine = create_engine(uri, echo=False, poolclass=NullPool)
session = make_session(engine)
```

The reporter asks how to configure statement and INSERT timeouts when creating the engine.

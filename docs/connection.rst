.. _connection:

Connection configuration
========================

ClickHouse SQLAlchemy uses the following syntax for the connection string:

    .. code-block::

     clickhouse<+driver>://<user>:<password>@<host>:<port>/<database>[?key=value..]

Where:

- **driver** is driver to use. Possible choices: ``http``, ``native``, ``asynch``.
  ``http`` is default. When you omit driver http is used.
- **database** is database connect to. Default is ``default``.
- **user** is database user. Defaults to ``'default'``.
- **password** of the user. Defaults to ``''`` (no password).
- **port** can be customized if ClickHouse server is listening on non-standard
  port.

Additional parameters are passed to driver.

Common options
--------------

- **engine_reflection** controls table engine reflection during table reflection.
  Engine reflection can be very slow if you have thousand of tables. You can
  disable reflection by setting this parameter to ``false``. Possible choices:
  ``true``/``false``. Default is ``true``.
- **server_version** can be used for eliminating initialization
  ``select version()`` query. Generally you shouldn't set this parameter and
  server version will be detected automatically.


Driver options
--------------

There are several options can be specified in query string.

HTTP
~~~~

- **port** is port ClickHouse server is bound to. Default is ``8123``.
- **timeout** in seconds. There is no timeout by default.
- **protocol** to use. Possible choices: ``http``, ``https``. ``http`` is default.
- **verify** controls certificate verification in ``https`` protocol.
  Possible choices: ``true``/``false``. Default is ``true``.

Simple DSN example:

    .. code-block:: RST

         clickhouse+http://host/db

DSN example for ClickHouse https port:

    .. code-block:: RST

         clickhouse+http://user:password@host:8443/db?protocol=https

When you are using `nginx` as proxy server for ClickHouse server connection
string might look like:

    .. code-block:: RST

         clickhouse+http://user:password@host:8124/test?protocol=https

Where ``8124`` is proxy port.

If you need control over the underlying HTTP connection, pass a `requests.Session
<https://requests.readthedocs.io/en/master/user/advanced/#session-objects>`_ instance
to ``create_engine()``, like so:

    .. code-block:: python

        from sqlalchemy import create_engine
        from requests import Session

        engine = create_engine(
            'clickhouse+http://localhost/test',
            connect_args={'http_session': Session()}
        )

.. _http-query-settings:

HTTP query settings
^^^^^^^^^^^^^^^^^^^

Pass ClickHouse query settings as a ``ch_settings`` mapping in
``create_engine(..., connect_args=...)``. The HTTP driver sends these defaults
with each request made by a connection from that engine. Do not put settings
such as ``max_threads`` directly in the connection URL. The URL's ``timeout``
option, for example, controls the HTTP client, not ClickHouse query execution.

Use ``statement.execution_options(settings=...)`` to override a setting for
one statement without changing the connection defaults:

.. code-block:: python

    from sqlalchemy import create_engine, text

    engine = create_engine(
        "clickhouse+http://user:password@localhost/default?timeout=30",
        connect_args={"ch_settings": {"max_threads": 2}},
    )
    stmt = text("SELECT getSetting('max_threads')")

    with engine.connect() as conn:
        default_threads = conn.scalar(stmt)  # 2
        override_threads = conn.scalar(
            stmt.execution_options(settings={"max_threads": 4})
        )  # 4
        next_threads = conn.scalar(stmt)  # 2

The HTTP driver appends a SQL ``SETTINGS`` clause, so use this option only with
statements that accept it. HTTP batch inserts (``executemany``) do not apply
statement-level settings; use ``ch_settings`` for those requests.


Native
~~~~~~

Please note that native connection **is not encrypted**. All data including
user/password is transferred in plain text. You should use this connection over
SSH or VPN (for example) while communicating over untrusted network.

Simple DSN example:

    .. code-block:: RST

        clickhouse+native://host/db

All connection string parameters are proxied to ``clickhouse-driver``.
See it's `parameters <https://clickhouse-driver.readthedocs.io/en/latest/api.html#clickhouse_driver.connection.Connection>`__.

Example DSN with LZ4 compression secured with Let's Encrypt certificate on server side:

    .. code-block:: python

        import certify

        dsn = (
            'clickhouse+native://user:pass@host/db?compression=lz4&'
            'secure=True&ca_certs={}'.format(certify.where())
        )

Example with multiple hosts

    .. code-block:: RST

        clickhouse+native://wronghost/default?alt_hosts=localhost:9000


Asynch
~~~~~~

Same as Native.

Simple DSN example:

    .. code-block:: RST

        clickhouse+asynch://host/db

All connection string parameters are proxied to ``asynch``.
See its `parameters <https://github.com/Leechael/ch-asyncio/blob/main/asynch/connection.py>`__.

.. _asynch-several-nodes:

Several nodes
^^^^^^^^^^^^^

One engine can use several ClickHouse nodes that hold the same data. Put the
first node in the URL and the other nodes in ``alt_hosts``:

.. code-block:: python

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        "clickhouse+asynch://user:password@node1:9000/db"
        "?alt_hosts=node2:9000,node3:9000&connect_timeout=3",
        connect_args={"disable_reconnect": True},
        pool_pre_ping=True,
    )

- ``alt_hosts`` is a comma-separated list of ``host:port``. The user, the
  password, the database and all options are the same for every node.
- ``connect_timeout`` is how many seconds to wait for one node before trying
  the next one. The default is 10.
- ``pool_pre_ping=True`` checks a pooled connection before it is used, and
  replaces it if its node is gone.
- ``disable_reconnect=True`` raises an error if the ping before a statement
  fails. The driver sends this ping whenever it uses an open connection.
  Without the option, it silently connects again, maybe to another node, and
  runs the statement there. Set it in ``connect_args``. It has no effect in
  the URL.

Limits:

- The nodes are tried in order, and only when a connection is opened. An open
  connection stays on its node, even after an earlier node comes back.
- If a node rejects the connection, for example because of a wrong password,
  the next node is not tried.
- A statement that was sent is never repeated on another node. If the
  connection is lost before the answer arrives, the statement raises an error,
  but the server may still have run it.
- After an error, the driver may close the connection itself, for example when
  the server rejects an ``INSERT``. The next statement then opens a new
  connection, maybe to another node, even with ``disable_reconnect=True``. If
  your statements depend on the same node, do not go on after an error.
- Replicas can lag behind. After a switch to another node, a query may miss
  the latest writes.
- A node that does not answer costs ``connect_timeout`` for every new
  connection. Replacing a pooled connection to such a node also costs
  ``sync_request_timeout``, which is 5 seconds by default.

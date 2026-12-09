
Types
=====

.. _http-array-results:

HTTP array results
------------------

Typed HTTP results return Python lists for ``Array`` columns with these
ClickHouse element types:

* ``String`` and ``Bool``.
* ``Int8`` through ``Int256`` and ``UInt8`` through ``UInt256``.
* ``Float32`` and ``Float64``.
* ``Nothing``, as in a bare empty array or an array containing only NULLs
  (``Array(Nullable(Nothing))``).

Supported arrays can be nested and can have nullable elements. For example,
``Array(Nullable(String))`` distinguishes the string ``'NULL'`` from a NULL
value returned as Python ``None``. ClickHouse does not allow wrapping an
entire array in ``Nullable``.

Previously, HTTP returned text for all array types. An array with an element
type outside the list above, such as ``Decimal``, ``Date``, ``DateTime``,
``FixedString``, ``UUID``, ``LowCardinality``, ``Tuple`` or ``Map``, still
returns its entire column value as text, even when the unsupported type
appears inside a nested array. Raw HTTP output is unchanged.

.. _nested-columns:

Nested columns
--------------

With ClickHouse's default ``flatten_nested=1``, a one-level ``Nested`` column
is stored as one physical ``Array`` column per child. Declare the logical
column as ``types.Nested`` and pass the row mappings as the second argument
to ``execute()``, not to ``Insert.values()``:

.. code-block:: python

    from sqlalchemy import Column, MetaData, create_engine, select

    from clickhouse_sqlalchemy import Table, engines, types

    engine = create_engine("clickhouse+native://localhost/default?flatten_nested=1")
    family = Table(
        "family", MetaData(),
        Column("id", types.UInt32),
        Column("members", types.Nested(
            Column("name", types.String),
            Column("age", types.UInt8),
        )),
        engines.Memory(),
    )
    rows = [
        {"id": 1, "members": {"name": ["Alice", "Bob"], "age": [34, 29]}},
        {"id": 2, "members": {"name": [], "age": []}},
    ]

    with engine.begin() as conn:
        family.create(conn, checkfirst=True)
        conn.execute(family.insert(), rows)
        members = conn.execute(select(
            family.c.members.name_, family.c.members.age,
        ).order_by(family.c.id)).all()

Pass a single dictionary for one row or a list of dictionaries for a batch.
Each ``members`` mapping must contain all declared child names with arrays
(lists or tuples) of the same length. Use empty arrays for a row with no
members. ``name_`` refers to the child named ``name`` without colliding with
SQLAlchemy's own column ``name`` attribute.

For HTTP, use the same synchronous example with this engine. Pass ClickHouse
settings in ``ch_settings``, not as top-level URL query parameters. See
:ref:`http-array-results` for the array types that HTTP returns as lists.

.. code-block:: python

    engine = create_engine(
        "clickhouse+http://localhost/default",
        connect_args={"ch_settings": {"flatten_nested": "1"}},
    )

For asynch, reuse the same ``family`` and ``rows`` with an async connection:

.. code-block:: python

    from sqlalchemy.ext.asyncio import create_async_engine

    async def insert_rows():
        engine = create_async_engine(
            "clickhouse+asynch://localhost/default?flatten_nested=1"
        )
        try:
            async with engine.begin() as conn:
                await conn.run_sync(family.create, checkfirst=True)
                await conn.execute(family.insert(), rows)
        finally:
            await engine.dispose()

Existing tables
~~~~~~~~~~~~~~~

Reflection follows ClickHouse's ``DESCRIBE TABLE`` output. An existing flattened
table reflects ``members.name`` and ``members.age`` as separate ``Array``
columns, not as a logical ``members`` column. Use the physical names when
reading and inserting through the reflected table:

.. code-block:: python

    with engine.begin() as conn:
        reflected = Table("family", MetaData(), autoload_with=conn)
        conn.execute(reflected.insert(), {
            "id": 3,
            "members.name": ["Carol"],
            "members.age": [41],
        })
        names = conn.scalars(select(reflected.c["members.name"])).all()

Only use these dotted keys with a table that actually declares those columns.
SQLAlchemy can discard unknown dotted keys on a table that declares a logical
``Nested`` column instead.

A table created with ``flatten_nested=0`` may reflect a logical ``Nested``
column, but the dialect does not support structured inserts into that column.
Changing the insert's setting does not change an existing table's layout.
Inserting into a ``Nested`` child of another ``Nested`` column or passing a
row-oriented payload such as ``{"members": [{"name": "Alice", "age": 34}]}``
is also unsupported.

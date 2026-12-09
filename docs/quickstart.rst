.. _quickstart:

Quickstart
==========

This example uses SQLAlchemy 2.0 and the native driver. Follow
:ref:`installation` first, then set the connection URL to a ClickHouse
development database that does not already contain a table named ``rate``.

Define and create a table
-------------------------

Use ``get_declarative_base()`` to define models backed by ClickHouse tables.
Pass the SQLAlchemy engine explicitly when you create the table.
Set ``wait_for_async_insert=1`` in the connection URL so the count sees the
inserted rows even if the server has asynchronous inserts enabled.

.. code-block:: python

    from sqlalchemy import Column, MetaData, create_engine

    from clickhouse_sqlalchemy import engines, get_declarative_base, types

    uri = 'clickhouse+native://localhost/default?wait_for_async_insert=1'
    engine = create_engine(uri)
    metadata = MetaData()
    Base = get_declarative_base(metadata=metadata)

    class Rate(Base):
        day = Column(types.Date, primary_key=True)
        value = Column(types.Int32)

        __table_args__ = (engines.Memory(),)

    Rate.__table__.create(engine)

Insert and query rows
---------------------

Use a session context manager to close the session after the example.
Pass a list of mappings to ``session.execute()`` for a batch insert, and use
``select()`` and ``session.scalar()`` to read the count.

.. code-block:: python

    from datetime import date, timedelta

    from sqlalchemy import func, select

    from clickhouse_sqlalchemy import make_session

    today = date.today()
    rates = [
        {'day': today - timedelta(days=i), 'value': 200 - i}
        for i in range(100)
    ]

    with make_session(engine) as session:
        session.execute(Rate.__table__.insert(), rates)
        session.commit()

        count = session.scalar(
            select(func.count(Rate.day))
            .where(Rate.day > today - timedelta(days=20))
        )

    print(count)  # 20

ClickHouse inserts are not rolled back by the SQLAlchemy session. To remove
the example table when you are done, call ``Rate.__table__.drop(engine)``.

For ClickHouse-specific statement methods such as ``final()`` and
``sample()``, use ``select`` from ``clickhouse_sqlalchemy``. Sessions created
with ``make_session()`` also expose these methods through ``session.query()``.

See :ref:`connection` for driver options and :ref:`features` for more examples.

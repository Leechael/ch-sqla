ch-sqla
========

.. image:: https://img.shields.io/pypi/v/ch-sqla.svg
   :target: https://pypi.org/project/ch-sqla/
   :alt: PyPI version

.. image:: https://img.shields.io/pypi/pyversions/ch-sqla.svg
   :target: https://pypi.org/project/ch-sqla/
   :alt: Python versions

.. image:: https://img.shields.io/github/license/Leechael/clickhouse-sqlalchemy.svg
   :target: https://github.com/Leechael/clickhouse-sqlalchemy/blob/main/LICENSE
   :alt: License

ClickHouse dialect for SQLAlchemy 2.0 and Alembic.

``ch-sqla`` is an actively maintained continuation of
`clickhouse-sqlalchemy <https://github.com/xzkostyan/clickhouse-sqlalchemy>`_.
It is published on PyPI as **ch-sqla** while keeping the
``clickhouse_sqlalchemy`` Python import package and all SQLAlchemy dialect URLs
(``clickhouse://``, ``clickhouse+http://``, ``clickhouse+native://``,
``clickhouse+asynch://``) unchanged for drop-in compatibility.

Highlights
----------

- **SQLAlchemy 2.0 native**: tested across SQLAlchemy 2.0.x (including 2.0.44+
  async cursor soft-close support).
- **Three ClickHouse transports**:
  - **HTTP** (``clickhouse://``, ``clickhouse+http://``) via ``requests``
  - **Native TCP** (``clickhouse+native://``) via `clickhouse-driver <https://github.com/mymarilyn/clickhouse-driver>`_
  - **Async Native TCP** (``clickhouse+asynch://``) via `ch-asyncio <https://pypi.org/project/ch-asyncio/>`_ (`Leechael/asynch <https://github.com/Leechael/asynch>`_)
- **ClickHouse-aware DDL, queries, and reflection**: MergeTree family engines,
  ``FINAL``, ``SAMPLE``, ``ARRAY JOIN``, ``LIMIT BY``, ``WITH TOTALS``, and
  Alembic migration support.
- **Reliable datetime & NULL semantics**: preserves ``DateTime64`` sub-second
  precision, sets ``join_use_nulls=1`` by default on ``clickhouse+asynch``, and
  declares ClickHouse's autocommit semantics explicitly.
- **Optional Pendulum result types**: opt into ``PendulumDateTime`` /
  ``PendulumDateTime64`` with ``ch-sqla[pendulum]``.

Installation
------------

Install from PyPI:

.. code-block:: bash

    pip install ch-sqla

The package requires SQLAlchemy ``>=2.0.0,<2.1.0``. For optional
`Pendulum <https://pendulum.eustace.io/>`_ datetime result types:

.. code-block:: bash

    pip install "ch-sqla[pendulum]"

To install the latest unreleased ``main`` branch from GitHub, make sure Git
is on your PATH so pip can fetch the package and its pinned ``asynch``
dependency:

.. code-block:: bash

    pip install "ch-sqla @ git+https://github.com/Leechael/clickhouse-sqlalchemy.git@main"

Migrating from upstream ``clickhouse-sqlalchemy``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``ch-sqla`` keeps the ``clickhouse_sqlalchemy`` module name and dialect entry
points so existing code and connection URLs continue to work without changes:

.. code-block:: bash

    pip uninstall clickhouse-sqlalchemy asynch
    pip install ch-sqla

.. note::

    Do not install both upstream ``clickhouse-sqlalchemy`` and ``ch-sqla`` in
    the same Python environment, as both provide the ``clickhouse_sqlalchemy``
    package and ``clickhouse.*`` SQLAlchemy dialect entry points.

Dialect URLs
------------

===========================  ==============================
URL scheme                   Driver
===========================  ==============================
``clickhouse://...``         HTTP (``requests``)
``clickhouse+http://...``    HTTP (``requests``)
``clickhouse+native://...``  Native TCP (``clickhouse-driver``)
``clickhouse+asynch://...``  Async Native TCP (``ch-asyncio``)
===========================  ==============================

Quick Start
-----------

Sync (SQLAlchemy 2.0)
~~~~~~~~~~~~~~~~~~~~~

Use a ClickHouse development database that does not already contain a
``rate`` table. Set ``wait_for_async_insert=1`` so the count sees the
inserted rows even if the server has asynchronous inserts enabled.

.. code-block:: python

    from datetime import date, timedelta

    from sqlalchemy import create_engine, func, insert, select
    from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

    from clickhouse_sqlalchemy import engines, types


    class Base(DeclarativeBase):
        pass


    class Rate(Base):
        __tablename__ = 'rate'

        day: Mapped[date] = mapped_column(types.Date, primary_key=True)
        value: Mapped[int] = mapped_column(types.Int32)

        __table_args__ = (engines.Memory(),)


    uri = 'clickhouse+native://localhost/default?wait_for_async_insert=1'
    engine = create_engine(uri)
    Rate.__table__.create(engine)

    today = date.today()
    rows = [
        {'day': today - timedelta(days=i), 'value': 200 - i}
        for i in range(100)
    ]

    with Session(engine) as session:
        session.execute(insert(Rate), rows)
        session.commit()

        count = session.scalar(
            select(func.count(Rate.day))
            .where(Rate.day > today - timedelta(days=20))
        )

    print(count)  # 20

ClickHouse inserts are not rolled back by the SQLAlchemy session.

Async (``clickhouse+asynch``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

After running the synchronous example, query the same table with the async
native driver:

.. code-block:: python

    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


    async def read_rates():
        async_engine = create_async_engine('clickhouse+asynch://localhost/default')
        async_session = async_sessionmaker(async_engine, expire_on_commit=False)

        stmt = select(Rate).order_by(Rate.day).limit(10)
        async with async_session() as session:
            result = await session.execute(stmt)
            rows = result.scalars().all()

        await async_engine.dispose()
        return rows


    rates = asyncio.run(read_rates())

When you're done with both examples, call ``Rate.__table__.drop(engine)``
to remove the example table.

Documentation
-------------

- `Installation guide <docs/installation.rst>`_
- `Quickstart <docs/quickstart.rst>`_ (including ``get_declarative_base()`` and
  ``make_session()``)
- `Connection & Drivers <docs/connection.rst>`_
- `Features <docs/features.rst>`_
- `Types <docs/types.rst>`_
- `Alembic Migrations <docs/migrations.rst>`_
- Upstream API reference: https://clickhouse-sqlalchemy.readthedocs.io

Development
-----------

This project is managed with `PDM <https://pdm-project.org/>`_. Install
development dependencies:

.. code-block:: bash

    python -m pip install pdm
    pdm install -G test -G lint -G coverage -G docs

Git hooks are managed by `prek <https://prek.j178.dev/>`_:

.. code-block:: bash

    pdm run prek install

Common development commands:

.. code-block:: bash

    pdm run fmt          # whitespace, EOF and line-ending fixers
    pdm run lint         # flake8 checks
    pdm run prek-all     # all configured pre-commit hooks
    pdm run test         # full pytest suite
    pdm run test-alembic # focused Alembic suite
    pdm run docs         # build Sphinx docs
    pdm build            # build sdist and wheel

Tests use the ``test-clickhouse-sqlalchemy`` database by default (dropped and
recreated automatically). Local ClickHouse connection overrides can be placed in
``.env.test``:

.. code-block:: bash

    TEST_CLICKHOUSE_URL=clickhouse+asynch://default:@127.0.0.1:9000/test-clickhouse-sqlalchemy
    TEST_CLICKHOUSE_HTTP_PORT=8123

Supported variables include ``TEST_CLICKHOUSE_HOST``, ``TEST_CLICKHOUSE_PORT``,
``TEST_CLICKHOUSE_HTTP_PORT``, ``TEST_CLICKHOUSE_DATABASE``,
``TEST_CLICKHOUSE_USER``, ``TEST_CLICKHOUSE_PASSWORD`` and ``TEST_ENV_FILE``.

License & Credits
-----------------

Distributed under the `MIT license <LICENSE>`_.

Original work by Konstantin Lebedev. Maintained by Leechael.

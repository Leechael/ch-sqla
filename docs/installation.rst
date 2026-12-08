.. _installation:

Installation
============

Python Version
--------------

``ch-sqla`` (``clickhouse_sqlalchemy``) supports Python 3.9 and newer.

Dependencies
------------

These distributions will be installed automatically when installing
``ch-sqla``:

* `clickhouse-driver`_ ClickHouse Python Driver with native (TCP) interface support.
* `requests`_ a simple and elegant HTTP library.
* `ch-asyncio`_ An asyncio ClickHouse Python Driver with native (TCP) interface support (import name ``asynch``).

.. _clickhouse-driver: https://pypi.org/project/clickhouse-driver/
.. _requests: https://pypi.org/project/requests/
.. _ch-asyncio: https://pypi.org/project/ch-asyncio/

If you are planning to use ``clickhouse-driver`` with compression you should
also install compression extras as well. See clickhouse-driver `documentation <https://clickhouse-driver.readthedocs.io>`_.

Installation from PyPI
----------------------

.. code-block:: bash

   pip install ch-sqla

With optional Pendulum datetime types:

.. code-block:: bash

   pip install "ch-sqla[pendulum]"

Do not install both upstream ``clickhouse-sqlalchemy`` and ``ch-sqla`` in the
same environment, as both provide the ``clickhouse_sqlalchemy`` Python package.

Installation from GitHub
------------------------

To install the latest unreleased ``main`` branch directly from GitHub:

.. code-block:: bash

   pip install "ch-sqla @ git+https://github.com/Leechael/clickhouse-sqlalchemy.git@main"

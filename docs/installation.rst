.. _installation:

Installation
============

Python Version
--------------

``ch-sqla`` (``clickhouse_sqlalchemy``) supports Python 3.9 and newer.

Dependencies
------------

These dependencies are installed automatically:

* `SQLAlchemy`_ 2.0 (versions ``>=2.0.0,<2.1.0``).
* `clickhouse-driver`_ for native (TCP) connections.
* `requests`_ for HTTP connections.
* `ch-asyncio`_ ``>=0.5.0`` for asyncio native (TCP) connections
  (import name ``asynch``; `source <https://github.com/Leechael/ch-asyncio>`_).

.. _SQLAlchemy: https://pypi.org/project/SQLAlchemy/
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

To install the latest unreleased ``main`` branch directly from GitHub, make
sure Git is available on your PATH. The ``ch-asyncio`` dependency is still
installed from PyPI:

.. code-block:: bash

   pip install "ch-sqla @ git+https://github.com/Leechael/ch-sqla.git@main"

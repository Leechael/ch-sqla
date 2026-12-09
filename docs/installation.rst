.. _installation:

Installation
============

Python Version
--------------

Clickhouse-sqlalchemy supports Python 3.9 and newer.

Dependencies
------------

These dependencies are installed automatically:

* `SQLAlchemy`_ 2.0 (versions ``>=2.0.0,<2.1.0``).
* `clickhouse-driver`_ for native (TCP) connections.
* `requests`_ for HTTP connections.
* `asynch`_ for asyncio native (TCP) connections, pinned to a Git revision.

.. _SQLAlchemy: https://pypi.org/project/SQLAlchemy/
.. _clickhouse-driver: https://pypi.org/project/clickhouse-driver/
.. _requests: https://pypi.org/project/requests/
.. _asynch: https://github.com/Leechael/asynch

If you are planning to use ``clickhouse-driver`` with compression you should
also install compression extras as well. See clickhouse-driver `documentation <https://clickhouse-driver.readthedocs.io>`_.

Installation from GitHub
------------------------

Install this fork from its ``main`` branch on GitHub. Git must be available
on your PATH for pip to fetch the package and its pinned ``asynch`` dependency.

.. code-block:: bash

    python -m pip install "clickhouse-sqlalchemy @ git+https://github.com/Leechael/clickhouse-sqlalchemy.git@main"

try:
    import pendulum
except ImportError as e:
    raise ImportError(
        "Pendulum support requires the 'pendulum' package. "
        "Install it with: pip install clickhouse-sqlalchemy[pendulum]"
    ) from e

from clickhouse_sqlalchemy.types.common import Date, DateTime, DateTime64


class PendulumDateTime(DateTime):
    def result_processor(self, dialect, coltype):
        parent_processor = super(
            PendulumDateTime, self).result_processor(dialect, coltype)

        def process(value):
            if value is None:
                return None
            if parent_processor is not None:
                value = parent_processor(value)
            return pendulum.instance(value)

        return process


class PendulumDateTime64(DateTime64):
    def result_processor(self, dialect, coltype):
        parent_processor = super(
            PendulumDateTime64, self).result_processor(dialect, coltype)

        def process(value):
            if value is None:
                return None
            if parent_processor is not None:
                value = parent_processor(value)
            return pendulum.instance(value)

        return process


class PendulumDate(Date):
    def result_processor(self, dialect, coltype):
        parent_processor = super(
            PendulumDate, self).result_processor(dialect, coltype)

        def process(value):
            if value is None:
                return None
            if parent_processor is not None:
                value = parent_processor(value)
            return pendulum.Date(value.year, value.month, value.day)

        return process

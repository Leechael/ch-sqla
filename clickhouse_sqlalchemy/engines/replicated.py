from .mergetree import (
    MergeTree, AggregatingMergeTree, CollapsingMergeTree,
    VersionedCollapsingMergeTree, ReplacingMergeTree, SummingMergeTree
)
from .util import parse_columns


_REPLICA_PAIR_REQUIRED = 'table_path and replica_name must be set together'


class ReplicatedEngineMixin(object):
    def __init__(self, table_path, replica_name):
        if (table_path is None) != (replica_name is None):
            raise ValueError(_REPLICA_PAIR_REQUIRED)
        self.table_path = table_path
        self.replica_name = replica_name

    def get_parameters(self):
        if self.table_path is None:
            return []
        return [
            "'{}'".format(self.table_path),
            "'{}'".format(self.replica_name)
        ]

    @classmethod
    def _reflect_replicated(cls, engine_full):
        # Metadata can contain either omitted defaults or a string pair.
        quotes = "'`\""
        engine = parse_columns(
            engine_full, delimeter=' ', quote_symbol=quotes, keep_quotes=True
        )[0]
        args = parse_columns(
            engine[len(cls.__name__) + 1:-1],
            quote_symbol=quotes, keep_quotes=True
        )
        if args and args[0].startswith("'"):
            if len(args) < 2 or not args[1].startswith("'"):
                raise ValueError(_REPLICA_PAIR_REQUIRED)
            return tuple(arg[1:-1] for arg in args[:2]), args[2:]

        return (None, None), args

    @classmethod
    def reflect(cls, table, engine_full, **kwargs):
        replica_args, args = cls._reflect_replicated(engine_full)
        columns = parse_columns(', '.join(args), quote_symbol='`"')
        return cls(
            *replica_args, *columns, **cls._reflect_merge_tree(table, **kwargs)
        )


class ReplicatedMergeTree(ReplicatedEngineMixin, MergeTree):
    def __init__(self, table_path=None, replica_name=None, *args, **kwargs):
        ReplicatedEngineMixin.__init__(self, table_path, replica_name)
        MergeTree.__init__(self, *args, **kwargs)

    def get_parameters(self):
        return self.extend_parameters(
            ReplicatedEngineMixin.get_parameters(self),
            MergeTree.get_parameters(self)
        )


class ReplicatedAggregatingMergeTree(ReplicatedEngineMixin,
                                     AggregatingMergeTree):
    def __init__(self, table_path=None, replica_name=None, *args, **kwargs):
        ReplicatedEngineMixin.__init__(self, table_path, replica_name)
        AggregatingMergeTree.__init__(self, *args, **kwargs)

    def get_parameters(self):
        return self.extend_parameters(
            ReplicatedEngineMixin.get_parameters(self),
            AggregatingMergeTree.get_parameters(self)
        )


class ReplicatedCollapsingMergeTree(ReplicatedEngineMixin,
                                    CollapsingMergeTree):
    def __init__(self, table_path=None, replica_name=None, *args, **kwargs):
        ReplicatedEngineMixin.__init__(self, table_path, replica_name)
        CollapsingMergeTree.__init__(self, *args, **kwargs)

    def get_parameters(self):
        return self.extend_parameters(
            ReplicatedEngineMixin.get_parameters(self),
            CollapsingMergeTree.get_parameters(self)
        )


class ReplicatedVersionedCollapsingMergeTree(ReplicatedEngineMixin,
                                             VersionedCollapsingMergeTree):
    def __init__(self, table_path=None, replica_name=None, *args, **kwargs):
        ReplicatedEngineMixin.__init__(self, table_path, replica_name)
        VersionedCollapsingMergeTree.__init__(self, *args, **kwargs)

    def get_parameters(self):
        return self.extend_parameters(
            ReplicatedEngineMixin.get_parameters(self),
            VersionedCollapsingMergeTree.get_parameters(self)
        )


class ReplicatedReplacingMergeTree(ReplicatedEngineMixin, ReplacingMergeTree):
    def __init__(self, table_path=None, replica_name=None, *args, **kwargs):
        ReplicatedEngineMixin.__init__(self, table_path, replica_name)
        ReplacingMergeTree.__init__(self, *args, **kwargs)

    def get_parameters(self):
        return self.extend_parameters(
            ReplicatedEngineMixin.get_parameters(self),
            ReplacingMergeTree.get_parameters(self)
        )

    @classmethod
    def reflect(cls, table, engine_full, **kwargs):
        replica_args, args = cls._reflect_replicated(engine_full)
        columns = parse_columns(', '.join(args), quote_symbol='`"')
        return cls(
            *replica_args,
            version=columns[0] if columns else None,
            is_deleted=columns[1] if len(columns) > 1 else None,
            **cls._reflect_merge_tree(table, **kwargs)
        )


class ReplicatedSummingMergeTree(ReplicatedEngineMixin, SummingMergeTree):
    def __init__(self, table_path=None, replica_name=None, *args, **kwargs):
        ReplicatedEngineMixin.__init__(self, table_path, replica_name)
        SummingMergeTree.__init__(self, *args, **kwargs)

    def get_parameters(self):
        return self.extend_parameters(
            ReplicatedEngineMixin.get_parameters(self),
            SummingMergeTree.get_parameters(self)
        )

    @classmethod
    def reflect(cls, table, engine_full, **kwargs):
        replica_args, args = cls._reflect_replicated(engine_full)
        columns = None
        if args:
            columns = tuple(parse_columns(
                args[0].strip('()'), quote_symbol='`"'
            ))

        return cls(
            *replica_args,
            columns=columns,
            **cls._reflect_merge_tree(table, **kwargs)
        )

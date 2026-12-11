from sqlalchemy import util as sa_util, types as sqltypes, exc, literal, schema
from sqlalchemy.sql import compiler, ClauseElement, expression
from sqlalchemy.sql.ddl import CreateColumn
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.util import to_list
from sqlalchemy.types import String


class ClickHouseDDLCompiler(compiler.DDLCompiler):
    def render_default_string(self, default):
        if isinstance(default, str):
            return self.sql_compiler.render_literal_value(
                default, sqltypes.STRINGTYPE
            )
        return self.sql_compiler.process(
            default, literal_binds=True, include_table=False
        )

    def _get_default_string(self, default, name):
        if default == "":
            return "''"
        sa_util.assert_arg_type(
            default, (String, ClauseElement, TextClause), name
        )

        if isinstance(default, String):
            return self.sql_compiler.render_literal_value(
                default, sqltypes.STRINGTYPE
            )
        else:
            return self.sql_compiler.process(
                default, literal_binds=True, include_table=False
            )

    def get_column_specification(self, column, *, include_after=True, **kw):
        colspec = (
            self.preparer.format_column(column)
            + " "
            + self.dialect.type_compiler.process(
                column.type, type_expression=column
            )
        )

        opts = column.dialect_options.get('clickhouse', {})

        if column.server_default is not None:
            if isinstance(
                column.server_default, (schema.Computed, schema.Identity)
            ):
                raise exc.CompileError(
                    'Computed and identity columns are not supported'
                )
            colspec += " DEFAULT " + self.render_default_string(
                column.server_default.arg
            )
        elif opts.get('materialized') is not None:
            colspec += " MATERIALIZED " + self._get_default_string(
                opts['materialized'], 'clickhouse_materialized'
            )
        elif opts.get('alias') is not None:
            colspec += " ALIAS " + self._get_default_string(
                opts['alias'], 'clickhouse_alias'
            )

        if column.comment is not None:
            literal = self.sql_compiler.render_literal_value(
                column.comment, sqltypes.String()
            )
            colspec += " COMMENT " + literal

        codec = opts.get('codec')
        if codec is not None:
            codecs = codec if isinstance(codec, (list, tuple)) else (codec,)
            colspec += ' CODEC(' + ', '.join(
                self.sql_compiler.process(item, literal_binds=True,
                                          include_table=False)
                if isinstance(item, ClauseElement) else item
                for item in codecs
            ) + ')'

        if include_after and opts.get('after') is not None:
            colspec += " AFTER " + self._get_default_string(
                opts['after'], 'clickhouse_after'
            )

        return colspec

    def visit_create_column(self, create, first_pk=False, **kw):
        column = create.element
        if column.system:
            return None

        # Alembic's ADD COLUMN calls get_column_specification directly.
        text = self.get_column_specification(
            column, first_pk=first_pk, include_after=False
        )
        const = ' '.join(
            self.process(constraint) for constraint in column.constraints
        )
        if const:
            text += ' ' + const
        return text

    def visit_clickhouse_alter_table(self, alter, **kw):
        table = self.preparer.format_table(alter.table)
        if alter.on_cluster:
            table += ' ON CLUSTER ' + self.preparer.quote(alter.on_cluster)
        actions = ', '.join(self.process(action) for action in alter.actions)
        return f'ALTER TABLE {table} {actions}'

    def visit_clickhouse_add_column(self, add, **kw):
        column = add.column
        spec = self.get_column_specification(column)
        constraints = ' '.join(self.process(c) for c in column.constraints)
        if constraints:
            spec += ' ' + constraints
        guard = 'IF NOT EXISTS ' if add.if_not_exists else ''
        return f'ADD COLUMN {guard}{spec}'

    def visit_clickhouse_drop_column(self, drop, **kw):
        guard = 'IF EXISTS ' if drop.if_exists else ''
        return f'DROP COLUMN {guard}{self.preparer.quote(drop.name)}'

    def visit_clickhouse_modify_column(self, modify, **kw):
        name = self.preparer.quote(modify.name)
        clause = f'MODIFY COLUMN {name}'
        if modify.type_ is not None:
            clause += ' ' + self.dialect.type_compiler.process(modify.type_)
        default = modify.server_default
        if default is None:
            remove = f'MODIFY COLUMN {name} REMOVE DEFAULT'
            return remove if modify.type_ is None else f'{remove}, {clause}'
        if default is not False:
            if isinstance(default, (schema.Computed, schema.Identity)):
                raise exc.CompileError(
                    'Computed and identity columns are not supported by '
                    'MODIFY COLUMN'
                )
            if isinstance(default, schema.DefaultClause):
                default = default.arg
            clause += ' DEFAULT ' + self.render_default_string(default)
        return clause

    def visit_skipping_index(self, index, *, if_not_exists=False, **kw):
        name = self.preparer.quote(index.name)
        expr = self.sql_compiler.process(
            index.expression, include_table=False, literal_binds=True
        )
        index_type = index.index_type
        if index.type_args:
            args = ', '.join(self.sql_compiler.process(
                literal(arg), literal_binds=True
            ) for arg in index.type_args)
            index_type += f'({args})'
        guard = 'IF NOT EXISTS ' if if_not_exists else ''
        return (f'INDEX {guard}{name} {expr} TYPE {index_type} '
                f'GRANULARITY {index.granularity}')

    def visit_clickhouse_add_index(self, add, **kw):
        return 'ADD ' + self.process(
            add.index, if_not_exists=add.if_not_exists
        )

    def visit_clickhouse_drop_index(self, drop, **kw):
        guard = 'IF EXISTS ' if drop.if_exists else ''
        return f'DROP INDEX {guard}{self.preparer.quote(drop.name)}'

    def visit_clickhouse_materialize_index(self, materialize, **kw):
        return 'MATERIALIZE INDEX ' + self.preparer.quote(materialize.name)

    def visit_primary_key_constraint(self, constraint, **kw):
        # Do not render PKs.
        return None

    def visit_foreign_key_constraint(self, constraint, **kw):
        # Do not render FKs.
        return None

    def _compile_param(self, expr, opt_list=False):
        compiler = self.sql_compiler

        # Do not render unnecessary brackets.
        if isinstance(expr, (list, tuple)) and len(expr) == 1 and opt_list:
            expr = expr[0]

        if isinstance(expr, (list, tuple)):
            return '(' + ', '.join(
                self._compile_param(el) for el in expr
            ) + ')'
        if not isinstance(expr, expression.ColumnClause):
            if not hasattr(expr, 'self_group'):
                # assuming base type (int, string, etc.)
                return str(expr)
            else:
                expr = expr.self_group()
        return compiler.process(
            expr, include_table=False, literal_binds=True
        )

    def visit_merge_tree(self, engine):
        param = engine.get_parameters()
        if param is None:
            param = '()'
        else:
            param = self._compile_param(to_list(param))

        text = '{0}{1}\n'.format(engine.name, param)
        if engine.partition_by:
            text += ' PARTITION BY {0}\n'.format(
                self._compile_param(
                    engine.partition_by.get_expressions_or_columns(),
                    opt_list=True
                )
            )
        if engine.order_by:
            text += ' ORDER BY {0}\n'.format(
                self._compile_param(
                    engine.order_by.get_expressions_or_columns(),
                    opt_list=True
                )
            )
        if engine.primary_key:
            if not engine.order_by:
                text += ' ORDER BY {0}\n'.format(
                    self._compile_param(
                        engine.primary_key.get_expressions_or_columns(),
                        opt_list=True
                    )
                )

            text += ' PRIMARY KEY {0}\n'.format(
                self._compile_param(
                    engine.primary_key.get_expressions_or_columns(),
                    opt_list=True
                )
            )
        if engine.sample_by:
            text += ' SAMPLE BY {0}\n'.format(
                self._compile_param(
                    engine.sample_by.get_expressions_or_columns()[0]
                )
            )
        if engine.ttl:
            compile = self.sql_compiler.process
            text += ' TTL {0}\n'.format(
                ',\n     '.join(
                    compile(i, include_table=False, literal_binds=True)
                    for i in engine.ttl.get_expressions_or_columns()
                )
            )
        if engine.settings:
            text += ' SETTINGS ' + ', '.join(
                '{key}={value}'.format(
                    key=key,
                    value=value
                )
                for key, value in sorted(engine.settings.items())
            )
        return text

    def visit_engine(self, engine):
        engine_params = engine.get_parameters()
        text = engine.name
        if not engine_params:
            return text

        text += '('

        compiled_params = []
        for param in engine_params:
            if isinstance(param, tuple):
                compiled = (
                    '('
                    + ', '.join(self._compile_param(p) for p in param)
                    + ')'
                )
            else:
                compiled = self._compile_param(param)

            compiled_params.append(compiled)

        text += ', '.join(compiled_params)

        return text + ')'

    def create_table_suffix(self, table):
        cluster = table.dialect_options['clickhouse']['cluster']
        if cluster:
            return 'ON CLUSTER ' + self.preparer.quote(cluster)

        return ''

    def post_create_table(self, table):
        engine = getattr(table, 'engine', None)

        if not engine:
            raise exc.CompileError("No engine for table '%s'" % table.name)

        text = ' ENGINE = ' + self.process(engine)

        if table.comment is not None:
            literal = self.sql_compiler.render_literal_value(
                table.comment, sqltypes.String()
            )
            text += ' COMMENT ' + literal
        return text

    def _create_view_prefix(self, create, kind):
        guard = 'IF NOT EXISTS ' if create.if_not_exists else ''
        name = self.preparer.format_table(create.element)
        text = f'CREATE {kind} {guard}{name}'
        if create.on_cluster:
            text += ' ON CLUSTER ' + self.preparer.quote(create.on_cluster)
        return text

    def visit_create_view(self, create, **kw):
        return self._create_view_prefix(create, 'VIEW') + (
            ' AS ' + self.sql_compiler.process(
                create.selectable, literal_binds=True
            )
        )

    def visit_create_materialized_view(self, create, **kw):
        if create.selectable is not None:
            text = self._create_view_prefix(create, 'MATERIALIZED VIEW')
            if create.to is not None:
                text += ' TO ' + self.preparer.format_table(create.to)
            else:
                text += self.post_create_table(create.storage).rstrip()
            if create.populate:
                text += ' POPULATE'
            return text + ' AS ' + self.sql_compiler.process(
                create.selectable, literal_binds=True
            )

        mv = create.element
        text = '\nCREATE MATERIALIZED VIEW '

        if create.if_not_exists:
            text += 'IF NOT EXISTS '

        text += self.preparer.format_table(mv)

        if mv.cluster:
            text += ' ON CLUSTER ' + self.preparer.quote(mv.cluster)

        if mv.to:
            text += ' TO ' + self.preparer.format_table(mv.inner_table)

        else:
            text += ' ('

            separator = ''

            for column in mv.inner_table.columns:
                processed = self.process(CreateColumn(column))
                if processed is not None:
                    text += separator
                    separator = ', '
                    text += processed

            text += ')'

            text += self.post_create_table(mv.inner_table)

        text += ' '

        if mv.populate:
            text += 'POPULATE '

        text += 'AS ' + self.sql_compiler.process(
            mv.mv_selectable, literal_binds=True
        )

        return text

    def visit_drop_table(self, drop):
        text = '\nDROP TABLE '

        if getattr(drop, "if_exists", False):
            text += 'IF EXISTS '

        rv = text + self.preparer.format_table(drop.element)

        if getattr(drop, "on_cluster", False):
            rv += (
                ' ON CLUSTER ' +
                self.preparer.quote(drop.on_cluster)
            )

        if getattr(drop, 'sync', False):
            rv += ' SYNC'

        return rv

    def visit_exchange_tables(self, exchange, **kw):
        left = self.preparer.format_table(exchange.left)
        right = self.preparer.format_table(exchange.right)
        text = f'EXCHANGE TABLES {left} AND {right}'
        if exchange.on_cluster:
            text += ' ON CLUSTER ' + self.preparer.quote(exchange.on_cluster)
        return text

    def visit_drop_view(self, drop, **kw):
        text = '\nDROP VIEW '

        if getattr(drop, "if_exists", False):
            text += 'IF EXISTS '

        rv = text + self.preparer.format_table(drop.element)

        if getattr(drop, "on_cluster", False):
            rv += (
                ' ON CLUSTER ' +
                self.preparer.quote(drop.on_cluster)
            )

        return rv

    def visit_set_table_comment(self, create, **kw):
        return "ALTER TABLE %s MODIFY COMMENT %s" % (
            self.preparer.format_table(create.element),
            self.sql_compiler.render_literal_value(
                create.element.comment, sqltypes.String()
            )
        )

    def visit_drop_table_comment(self, create, **kw):
        return "ALTER TABLE %s MODIFY COMMENT ''" % (
            self.preparer.format_table(create.element)
        )

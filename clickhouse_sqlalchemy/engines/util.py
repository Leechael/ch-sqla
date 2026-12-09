

def parse_columns(str_columns, delimeter=',', quote_symbol='`',
                  escape_symbol='\\', keep_quotes=False):
    if not str_columns:
        return []

    in_column = False
    quoted = None
    prev_symbol = None
    brackets_count = 0

    rv = []
    col = ''
    for i, x in enumerate(str_columns + delimeter):
        if x == delimeter and not quoted and brackets_count == 0:
            in_column = False
            rv.append(col)
            col = ''

        elif x == ' ' and not in_column:
            continue

        elif x == '(' and not quoted:
            brackets_count += 1
            col += x

        elif x == ')' and not quoted:
            brackets_count -= 1
            col += x

        else:
            if x in quote_symbol and (quoted is None or x == quoted):
                if prev_symbol != escape_symbol:
                    if quoted is None:
                        quoted = x
                        in_column = True
                    else:
                        quoted = None
                        in_column = False
                elif not keep_quotes:
                    col = col[:-1] + x

                if keep_quotes:
                    col += x

            else:
                if not in_column:
                    in_column = True

                col += x

        prev_symbol = x

    return rv

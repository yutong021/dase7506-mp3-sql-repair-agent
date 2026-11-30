"""Cue-triggered rescue rewrites.

These candidates are only checked after the draft and the best-ranked proposal
have both failed the public example, and only when that example is non-empty,
so a rescue can never displace a proposal that already reproduces it.
Every rule is keyed on question wording and the observed schema; no task IDs,
references or database files are used.
"""
import re
from sqlglot import exp
from advanced import parse, key, tables_of, schema_map, column_names, words, fk_graph

NUMBERS = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7,
           'eight': 8, 'nine': 9, 'ten': 10}
NUMBER = r'(\d+|' + '|'.join(NUMBERS) + r')'
COUNT_CUES = [(r'\b(?:at least|no fewer than|no less than)\s+' + NUMBER + r'\b', exp.GTE),
              (r'\b' + NUMBER + r'\s+or more\b', exp.GTE),
              (r'\b(?:more than|over)\s+' + NUMBER + r'\b', exp.GT),
              (r'\b(?:at most|no more than)\s+' + NUMBER + r'\b', exp.LTE),
              (r'\b(?:fewer than|less than)\s+' + NUMBER + r'\b', exp.LT),
              (r'\bexactly\s+' + NUMBER + r'\b', exp.EQ)]
AVERAGE = re.compile(r'\b(older|younger|higher|lower|greater|more|less|larger|smaller|longer|shorter|'
                     r'taller|heavier|bigger|above|below|over|under)\s+than\s+(?:the\s+)?average'
                     r'|\b(above|below|over|under)\s+(?:the\s+)?average')
LOWER = {'younger', 'lower', 'less', 'smaller', 'shorter', 'below', 'under'}
ADJECTIVE = {'older': 'age', 'younger': 'age', 'taller': 'height', 'heavier': 'weight',
             'longer': 'length', 'shorter': 'length'}
STOP = {'of', 'in', 'the', 'a', 'an', 'to', 'for', 'and', 'or', 'id', 'by', 'is', 'are', 'that', 'have', 'has'}


def identifier(name):
    return exp.to_identifier(name, quoted=not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name))


def resolver(select, schema):
    sm = schema_map(schema)
    active = {t.alias_or_name.lower(): t.name.lower() for t in tables_of(select)}
    def owner(column):
        if column.table:
            physical = active.get(column.table.lower(), column.table.lower())
            return physical if physical in sm else None
        found = [p for p in dict.fromkeys(active.values()) if p in sm and column.name.lower() in column_names(sm[p])]
        return found[0] if found else None
    return sm, active, owner


def real_name(table, name):
    return next((c['name'] for c in table['columns'] if c['name'].lower() == name.lower()), None)


def numeric(column):
    kind = column['type'].lower()
    return not any(x in kind for x in ('text', 'char', 'date', 'time', 'blob', 'bool'))


def count_cue(q):
    for pattern, operator in COUNT_CUES:
        match = re.search(pattern, q)
        if match:
            value = match.group(1)
            number = int(value) if value.isdigit() else NUMBERS[value]
            if number <= 20:
                return operator, number
    return None


def grouped_counts(tree, q, schema):
    cue = count_cue(q)
    if cue is None or not isinstance(tree, exp.Select):
        return []
    operator, number = cue
    sm, active, owner = resolver(tree, schema)
    columns = [e.this if isinstance(e, exp.Alias) else e for e in tree.expressions]
    if not columns or not all(isinstance(c, exp.Column) for c in columns):
        return []
    owners = {owner(c) for c in columns}
    if len(owners) != 1 or None in owners:
        return []
    drafted = next(iter(owners))
    qw = words(q) - STOP
    wanted = [c.name.lower() for c in columns]
    # The same column name may live in several tables; prefer the one the question names.
    holders = [p for p in sm if all(n in column_names(sm[p]) for n in wanted)]
    holders.sort(key=lambda p: (-len(words(p) & qw), p != drafted))
    results = []
    for position, physical in enumerate(holders[:2]):
        results += grouped_for(tree, q, schema, sm, owner, physical, columns, operator, number,
                               full=position == 0, keep_filters=physical == drafted)
    return results


def grouped_for(tree, q, schema, sm, owner, physical, columns, operator, number, full, keep_filters):
    table = sm[physical]
    names = [real_name(table, c.name) for c in columns]
    if None in names:
        return []
    having = operator(this=exp.Count(this=exp.Star()), expression=exp.Literal.number(number))
    def base(qualified):
        return [exp.Column(this=identifier(n), table=identifier(table['name']) if qualified else None) for n in names]
    results = []
    # Entity-level filters on the grouped table are kept when the draft had them.
    kept = []
    where = tree.args.get('where')
    if where is not None:
        for condition in (list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]):
            if not isinstance(condition, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ)):
                continue
            if not isinstance(condition.this, exp.Column) or not isinstance(condition.expression, exp.Literal):
                continue
            if not keep_filters or owner(condition.this) != physical:
                continue
            if not condition.expression.is_string and float(condition.expression.this) == number:
                continue
            copy = condition.copy(); copy.this.set('table', None)
            kept.append(copy)
    plain = exp.Select(expressions=base(False)).from_(exp.to_table(table['name']))
    plain = plain.group_by(*base(False)).having(having.copy())
    if kept:
        filtered = exp.Select(expressions=base(False)).from_(exp.to_table(table['name'])).where(exp.and_(*kept))
        results.append(filtered.group_by(*base(False)).having(having.copy()))
    results.append(plain)
    if not full:
        return results
    # Counting related child rows of each entity.
    qw = words(q) - STOP
    primary = [c['name'] for c in table['columns'] if c['pk']]
    neighbours = []
    for other, left, right in fk_graph(schema).get(physical, []):
        overlap = len((words(other) - words(physical)) & qw)
        if overlap and other != physical:
            neighbours.append((overlap, other, left, right))
    related = []
    for _, other, left, right in sorted(neighbours, key=lambda n: -n[0])[:1]:
        join = exp.Select(expressions=base(True)).from_(exp.to_table(table['name'])).join(
            exp.to_table(sm[other]['name']),
            on=exp.EQ(this=exp.Column(this=identifier(left), table=identifier(table['name'])),
                      expression=exp.Column(this=identifier(right), table=identifier(sm[other]['name']))))
        group = [exp.Column(this=identifier(primary[0]), table=identifier(table['name']))] if len(primary) == 1 else base(True)
        related.append(join.group_by(*group).having(having.copy()))
    return related + results if related else results


def above_average(tree, q, schema):
    match = AVERAGE.search(q)
    if match is None or not isinstance(tree, exp.Select):
        return []
    word = match.group(1) or match.group(2)
    where = tree.args.get('where')
    if where is not None and any(isinstance(n, exp.Avg) for n in where.walk()):
        return []
    sm, active, owner = resolver(tree, schema)
    qw = words(q) - STOP
    choices = []
    for alias, physical in active.items():
        if physical not in sm:
            continue
        for position, column in enumerate(sm[physical]['columns']):
            if not numeric(column) or column['pk']:
                continue
            score = len(words(column['name']) & qw)
            if ADJECTIVE.get(word) and ADJECTIVE[word] in column['name'].lower():
                score += 5
            if score:
                choices.append((score, -position, alias, physical, column['name']))
    if not choices:
        return []
    _, _, alias, physical, name = max(choices)
    qualified = len(active) > 1
    column = exp.Column(this=identifier(name), table=identifier(alias) if qualified else None)
    inner = exp.Select(expressions=[exp.Avg(this=exp.Column(this=identifier(name)))]).from_(exp.to_table(sm[physical]['name']))
    comparison = (exp.LT if word in LOWER else exp.GT)(this=column, expression=exp.Subquery(this=inner))
    changed = tree.copy()
    existing = changed.args.get('where')
    changed.set('where', exp.Where(this=exp.and_(existing.this, comparison) if existing is not None else comparison))
    return [changed]


def clock_minutes(tree, q, schema):
    match = re.search(r'\b(\d+)\s*-?\s*minutes?\b', q)
    if match is None:
        return []
    minutes = match.group(1)
    changed = tree.copy(); modified = False
    for node in list(changed.find_all(exp.EQ)):
        if isinstance(node.this, exp.Column) and isinstance(node.expression, exp.Literal) and \
                node.expression.this.strip() == minutes:
            node.replace(exp.Like(this=node.this.copy(), expression=exp.Literal.string(minutes + ':%')))
            modified = True
    return [changed] if modified else []


def sibling_columns(tree, q, schema):
    if not isinstance(tree, exp.Select):
        return []
    sm, active, owner = resolver(tree, schema)
    qw = words(q) - STOP
    joined = {id(c) for join in tree.find_all(exp.Join) if join.args.get('on') is not None
              for c in join.args['on'].find_all(exp.Column)}
    sites = [c for c in tree.find_all(exp.Column) if id(c) not in joined]
    used = {(owner(c), c.name.lower()) for c in tree.find_all(exp.Column)}
    best = None
    for column in sites:
        physical = owner(column)
        if physical is None or physical not in sm:
            continue
        current = words(column.name)
        for sibling in sm[physical]['columns']:
            name = sibling['name']
            if name.lower() == column.name.lower() or (physical, name.lower()) in used:
                continue
            other = words(name)
            if not (other & current) or sibling['pk']:
                continue
            gain = len(other & qw) - len(current & qw)
            if gain > 0 and (best is None or gain > best[0]):
                best = (gain, physical, column.name.lower(), name)
    if best is None:
        return []
    _, physical, old, new = best
    changed = tree.copy()
    _, _, changed_owner = resolver(changed, schema)
    for column in list(changed.find_all(exp.Column)):
        if column.name.lower() == old and changed_owner(column) == physical:
            column.set('this', identifier(new))
    return [changed]


RULES = (('clock-minutes', clock_minutes), ('above-average', above_average),
         ('grouped-count', grouped_counts), ('sibling-column', sibling_columns))


def rescue(proposals, observation, schema, limit=2, sources=5, disabled=()):
    """Return at most `limit` rescue SQL strings ordered by rule then source rank."""
    question = observation['task']['question']; q = question.lower()
    width = len(observation['example']['columns'])
    trees = []
    for proposal in proposals:
        tree = parse(proposal['sql'])
        if isinstance(tree, exp.Select) and len(tree.expressions) == width:
            trees.append(tree)
        if len(trees) >= sources:
            break
    known = {key(p['sql']) for p in proposals}
    per_rule = []
    for name, rule in RULES:
        if name in disabled:
            continue
        found = []
        for tree in trees:
            try:
                generated = rule(tree, q, schema)
            except Exception:
                generated = []
            for candidate in generated:
                sql = candidate.sql(dialect='sqlite')
                identity = key(sql)
                if parse(sql) is None or len(sql.encode()) > 16000 or identity in known:
                    continue
                known.add(identity); found.append((sql, name))
        per_rule.append(found)
    ordered = []
    depth = 0
    while len(ordered) < limit and any(depth < len(found) for found in per_rule):
        for found in per_rule:
            if depth < len(found) and len(ordered) < limit:
                ordered.append(found[depth])
        depth += 1
    return ordered

"""Schema-guided SQL proposals. Only observations and training-derived rules are used."""
from collections import Counter, deque
from functools import lru_cache
import json
from pathlib import Path
import difflib
import re

import sqlglot
from sqlglot import exp


def parse(sql):
    try:
        nodes = sqlglot.parse(sql, read="sqlite")
        if len(nodes) == 1 and isinstance(nodes[0], (exp.Select, exp.SetOperation)):
            if not any(isinstance(n, (exp.Insert, exp.Update, exp.Delete, exp.Create,
                                      exp.Drop, exp.Command, exp.Into)) for n in nodes[0].walk()):
                return nodes[0]
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        pass
    return None


@lru_cache(maxsize=32768)
def key(sql):
    tree = parse(sql)
    if tree is None:
        return sql.strip()
    # Alpha-equivalent aliases must not consume multiple tool calls.
    for select in tree.find_all(exp.Select):
        inline_aliases(select)
        select.set("expressions", [e.this.copy() if isinstance(e, exp.Alias) else e for e in select.expressions])
        tables = tables_of(select)
        counts = Counter(t.name.lower() for t in tables)
        mapping = {t.alias_or_name.lower(): t.name.lower() for t in tables
                   if counts[t.name.lower()] == 1}
        for col in columns_of(select, joins=True):
            if col.table.lower() in mapping:
                col.set("table", exp.to_identifier(mapping[col.table.lower()]))
        for table in tables:
            if table.alias_or_name.lower() in mapping:
                table.set("alias", None)
    return tree.sql(dialect="sqlite", normalize=True)


def tables_of(select):
    source = select.args.get("from")
    tables = [source.this] if source is not None and isinstance(source.this, exp.Table) else []
    return tables + [j.this for j in select.args.get("joins", []) if isinstance(j.this, exp.Table)]


def columns_of(select, joins=False):
    return [c for c in select.find_all(exp.Column)
            if c.find_ancestor(exp.Select) is select
            and (joins or not c.find_ancestor(exp.Join))]


def bare(node):
    if isinstance(node, exp.Alias):
        node = node.this
    node = node.copy()
    for col in node.find_all(exp.Column):
        col.set("table", None)
    return node.sql(dialect="sqlite", normalize=True).lower()


def words(text):
    result = set()
    for word in re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower()):
        word={'people':'person','children':'child','men':'man','women':'woman','won':'win','taught':'teach','sang':'sing','sung':'sing'}.get(word,word)
        if word.endswith("ies"):
            word = word[:-3] + "y"
        elif word.endswith(('sses','shes','ches','xes','zes')):
            word=word[:-2]
        elif word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if len(word)>6 and word.endswith("ing"):
            word=word[:-3]
            if len(word)>3 and word[-1]==word[-2]:word=word[:-1]
        elif len(word)>5 and word.endswith("ed"):
            word=word[:-2]
        elif len(word)>5 and word.endswith("er"):
            word=word[:-2]
        result.add(word)
    return result


def schema_map(schema):
    return {t["name"].lower(): t for t in schema}


def column_names(table):
    return {c["name"].lower() for c in table["columns"]}


def invalid_references(select, schema):
    sm = schema_map(schema)
    active = {t.alias_or_name.lower():t.name.lower() for t in tables_of(select)}
    return any(c.table and (active.get(c.table.lower(), c.table.lower()) not in sm or
               c.name.lower() not in column_names(sm[active.get(c.table.lower(), c.table.lower())]))
               for c in columns_of(select, joins=True))


def single_relations(tree, headers, schema, question):
    if not isinstance(tree, exp.Select):
        return []
    qw = words(question)
    active = {t.name.lower() for t in tables_of(tree)}
    bad = invalid_references(tree, schema)
    parsed = []
    for header in headers:
        try: parsed.append(sqlglot.parse_one(header, read="sqlite"))
        except (sqlglot.errors.SqlglotError, ValueError): return []
    names = {c.name.lower() for e in parsed for c in e.find_all(exp.Column)}
    result = []
    for meta in schema:
        physical = meta["name"].lower()
        available = column_names(meta)
        overlap = len(words(meta["name"]) & qw - {"of", "in", "the", "record"})
        if not names <= available or not (overlap or physical in active):
            continue
        if tree.args.get("group") and not bad:
            continue
        c = tree.copy(); inline_aliases(c)
        valid = True
        for clause_name in ("where", "order", "group", "having"):
            clause = c.args.get(clause_name)
            if clause is None:
                continue
            for column in clause.find_all(exp.Column):
                if column.name.lower() not in available:
                    # An origin/destination phrase grounds a common schema mismatch.
                    choices = []
                    if clause_name == "where" and isinstance(column.parent, (exp.EQ, exp.NEQ)):
                        literal = column.parent.expression
                        if isinstance(literal, exp.Literal) and literal.is_string:
                            for cue, synonyms in (("from", ("origin", "source", "departure")),
                                                  ("to", ("destination", "arrival"))):
                                if re.search(r"\b"+cue+r"\s+[\"']?"+re.escape(literal.this),question,re.I):
                                    choices += [n for n in available if any(s in n for s in synonyms)]
                    if len(choices) != 1:
                        valid = False; break
                    column.set("this", exp.to_identifier(choices[0]))
                if column.find_ancestor(exp.Select) is c:
                    column.set("table", exp.to_identifier(meta["name"]))
            if not valid:
                break
        if not valid:
            continue
        expressions = [e.copy() for e in parsed]
        if any(isinstance(e, (exp.Select, exp.Literal, exp.Star)) for e in expressions):
            continue
        for expression in expressions:
            for column in expression.find_all(exp.Column):
                column.set("table", exp.to_identifier(meta["name"]))
        c.set("expressions", expressions)
        c.set("from", exp.From(this=exp.to_table(meta["name"])))
        c.set("joins", [])
        penalty = 7 if tree.args.get("joins") and any(isinstance(e, exp.Count) for e in c.walk()) else 0
        bonus = min(6, overlap*3) - penalty + (4 if bad else -1)
        result.append((c, bonus, "single-relation"))
    return result


def inline_aliases(select):
    aliases = {e.alias.lower(): e.this for e in select.expressions if isinstance(e, exp.Alias)}
    for part in ("group", "order", "having"):
        clause = select.args.get(part)
        if clause is None:
            continue
        for column in list(clause.find_all(exp.Column)):
            if not column.table and column.name.lower() in aliases:
                column.replace(aliases[column.name.lower()].copy())


def align_projection(tree, headers, schema):
    changed = tree.copy()
    sm = schema_map(schema)
    for select in [changed] if isinstance(changed, exp.Select) else [changed.left, changed.right]:
        if not isinstance(select, exp.Select):
            return None
        inline_aliases(select)
        tables = tables_of(select)
        active = {t.alias_or_name.lower(): t.name.lower() for t in tables}
        original = select.expressions
        expressions = []
        used = set()
        header_aliases = {}
        for header in headers:
            try:
                expression = sqlglot.parse_one(header, read="sqlite")
            except (sqlglot.errors.SqlglotError, ValueError):
                return None
            if expression is None or isinstance(expression, (exp.Select, exp.Literal, exp.Star)):
                return None
            matches = [i for i, e in enumerate(original) if bare(e) == bare(expression)]
            if matches:
                index = next((i for i in matches if i not in used), matches[0])
                used.add(index)
                e = original[index]
                expressions.append((e.this if isinstance(e, exp.Alias) else e).copy())
                continue
            for col in expression.find_all(exp.Column):
                name = col.name.lower()
                # Preserve the interpretation of the original projection first.
                old = [c for e in original for c in e.find_all(exp.Column) if c.name.lower() == name]
                choices = [alias for alias, table in active.items()
                           if table in sm and name in column_names(sm[table])]
                header_alias = col.table.lower()
                used_aliases = set(header_aliases.values())
                if header_alias in header_aliases and header_aliases[header_alias] in choices:
                    alias = header_aliases[header_alias]
                elif old and old[0].table.lower() in choices:
                    alias = next((c.table.lower() for c in old if c.table.lower() not in used_aliases),old[0].table.lower())
                elif len(choices) == 1:
                    alias = choices[0]
                elif choices:
                    alias = choices[0]
                else:
                    physical = [table for table, meta in sm.items() if name in column_names(meta)]
                    if len(physical) != 1:
                        return None
                    alias = physical[0]
                col.set("table", exp.to_identifier(alias))
                if header_alias:
                    header_aliases[header_alias]=alias.lower()
            expressions.append(expression)
        select.set("expressions", expressions)
    return changed


def count_stars(tree):
    changed = tree.copy()
    modified = False
    for count in changed.find_all(exp.Count):
        if not isinstance(count.this, exp.Star):
            count.set("this", exp.Star())
            modified = True
    return changed if modified else None


def unused_join_prunes(tree, question, schema=None):
    if not isinstance(tree, exp.Select):
        return []
    result = []
    question_words = words(question)
    current = [tree]
    seen = set()
    for _ in range(3):
        following = []
        for select in current:
            tables = tables_of(select)
            aliases = {t.alias_or_name.lower() for t in tables}
            references = {c.table.lower() for c in columns_of(select) if c.table}
            if any(not c.table for c in columns_of(select)):
                continue
            for table in tables:
                alias = table.alias_or_name.lower()
                if alias in references or len(tables) < 2:
                    continue
                # Remove only a leaf of the join graph.
                neighbours = set()
                for join in select.args.get("joins", []):
                    on = join.args.get("on")
                    if on is None:
                        continue
                    mentioned = {c.table.lower() for c in on.find_all(exp.Column)}
                    if alias in mentioned:
                        neighbours |= mentioned - {alias}
                if len(neighbours) > 1:
                    continue
                if schema and any(isinstance(n, exp.Count) for n in select.walk()):
                    sm = schema_map(schema)
                    join_columns = [x.name.lower() for j in select.args.get("joins", [])
                                    for x in (j.args["on"].find_all(exp.Column) if j.args.get("on") else [])
                                    if x.table.lower() == alias]
                    primary = {x["name"].lower() for x in sm.get(table.name.lower(), {}).get("columns", []) if x["pk"]}
                    # Dropping a many-side relation changes the counted population.
                    if not join_columns or not set(join_columns) <= primary:
                        continue
                match = words(table.name) & question_words - {"of", "in", "the", "record"}
                if match and len(words(table.name) - {"of", "in", "the"}) == 1:
                    continue
                c = select.copy()
                kept = [t for t in tables_of(c) if t.alias_or_name.lower() != alias]
                if not kept:
                    continue
                joins = []
                for join in c.args.get("joins", []):
                    if join.this.alias_or_name.lower() == alias:
                        continue
                    on = join.args.get("on")
                    if on is not None and any(x.table.lower() == alias for x in on.find_all(exp.Column)):
                        continue
                    joins.append(join)
                root = c.args["from"].this
                if root.alias_or_name.lower() == alias:
                    new_root = kept[0]
                    joins = [j for j in joins if j.this.alias_or_name.lower() != new_root.alias_or_name.lower()]
                    c.set("from", exp.From(this=new_root.copy()))
                c.set("joins", joins)
                sql = c.sql(dialect="sqlite")
                if sql in seen:
                    continue
                seen.add(sql)
                result.append((c, 4 if not match else -5))
                following.append(c)
        current = following[:12]
    return result


def fk_graph(schema):
    sm = schema_map(schema)
    graph = {name: [] for name in sm}
    for name, meta in sm.items():
        for fk in meta["foreign_keys"]:
            other = fk["table"].lower()
            if other not in sm:
                continue
            left, right = fk["from"], fk["to"]
            graph[name].append((other, left, right))
            graph[other].append((name, right, left))
    # Some course schemas have no declared foreign keys. Infer only shared keys.
    for a, ma in sm.items():
        for b, mb in sm.items():
            if a == b:
                continue
            shared = column_names(ma) & column_names(mb)
            for col in shared:
                pk_b = any(c["name"].lower() == col and c["pk"] for c in mb["columns"])
                if pk_b and col != "id" and (col.endswith("id") or col.endswith("_code")):
                    if not any(e[0] == b and e[1].lower() == col for e in graph[a]):
                        graph[a].append((b, col, col))
                        graph[b].append((a, col, col))
    return graph


def rebuild_joins(tree, schema):
    if not isinstance(tree, exp.Select):
        return None
    changed = tree.copy()
    sm = schema_map(schema)
    active = {t.alias_or_name.lower(): t.name.lower() for t in tables_of(changed)}
    if len(set(active.values())) != len(active):
        return None
    if any(j.args.get("side") for j in changed.args.get("joins", [])):
        return None
    alias_for = {physical: alias for alias, physical in active.items()}
    required = []
    for column in columns_of(changed):
        name = column.name.lower()
        physical = active.get(column.table.lower(), column.table.lower())
        if physical not in sm or name not in column_names(sm[physical]):
            choices = [t for t, meta in sm.items() if name in column_names(meta)]
            existing = [t for t in choices if t in active.values()]
            if len(existing) == 1:
                physical = existing[0]
            elif len(choices) == 1:
                physical = choices[0]
            else:
                return None
        alias = alias_for.setdefault(physical, physical)
        column.set("table", exp.to_identifier(alias))
        if physical not in required:
            required.append(physical)
    if not required:
        return None
    # Keep existing relation roles; join pruning is a separate explicit proposal.
    for physical in active.values():
        if physical in sm and physical not in required:
            required.append(physical)
    graph = fk_graph(schema)
    linked = {required[0]}
    edges = []
    for target in required[1:]:
        if target in linked:
            continue
        queue = deque((start, []) for start in linked)
        seen = set(linked)
        found = None
        while queue:
            node, path = queue.popleft()
            for other, left, right in graph.get(node, []):
                if other in seen:
                    continue
                next_path = path + [(node, other, left, right)]
                if other == target:
                    found = next_path
                    break
                seen.add(other)
                queue.append((other, next_path))
            if found is not None:
                break
        if found is None:
            return None
        for a, b, left, right in found:
            if b not in linked:
                edges.append((a, b, left, right))
                linked.add(b)
                alias_for.setdefault(b, b)
    def table(name):
        node = exp.Table(this=exp.to_identifier(sm[name]["name"]))
        if alias_for[name] != name:
            node.set("alias", exp.TableAlias(this=exp.to_identifier(alias_for[name])))
        return node
    changed.set("from", exp.From(this=table(required[0])))
    joins = []
    for a, b, left, right in edges:
        joins.append(exp.Join(this=table(b), on=exp.EQ(
            this=exp.column(left, table=alias_for[a]),
            expression=exp.column(right, table=alias_for[b]))))
    changed.set("joins", joins)
    return changed


def relational_variants(tree, question, headers, schema):
    if not isinstance(tree, exp.Select):
        return []
    result = []
    from extra import extra_variants
    result.extend(extra_variants(tree,question,headers,schema))
    q = question.lower()
    result.extend(single_relations(tree, headers, schema, question))
    explicit_distinct = bool(re.search(r"\b(distinct|different|unique)\b", q))
    if tree.args.get("distinct") and not explicit_distinct:
        c = tree.copy(); c.set("distinct", None)
        result.append((c, 3, "bag-semantics"))
    if not tree.args.get("distinct") and not tree.args.get("group"):
        if not any(isinstance(x, exp.AggFunc) for e in tree.expressions for x in e.walk()):
            c = tree.copy(); c.set("distinct", exp.Distinct())
            result.append((c, 2 if explicit_distinct else -1, "distinct"))
    if any(re.match(r"count\(\*\)", h, re.I) for h in headers) or tree.args.get("group"):
        c = count_stars(tree)
        if c is not None:
            result.append((c, 1, "row-count"))
    for c, priority in unused_join_prunes(tree, question, schema):
        result.append((c, priority, "unused-join"))
    rebuilt = rebuild_joins(tree, schema)
    if rebuilt is not None and key(rebuilt.sql(dialect="sqlite")) != key(tree.sql(dialect="sqlite")):
        # A valid FK path also eliminates hallucinated join columns.
        sm = schema_map(schema)
        active = {t.alias_or_name.lower():t.name.lower() for t in tables_of(tree)}
        invalid = any(c.table and (active.get(c.table.lower(),c.table.lower()) not in sm or
                      c.name.lower() not in column_names(sm[active.get(c.table.lower(),c.table.lower())]))
                      for c in columns_of(tree, joins=True))
        result.append((rebuilt, 7 if invalid else 0, "schema-join"))

    # For averages/sums of entities, do not multiply an entity by child rows.
    aggregates = [e for item in tree.expressions for e in item.find_all(exp.AggFunc)]
    if aggregates and all(isinstance(a, (exp.Avg, exp.Sum, exp.Min, exp.Max)) for a in aggregates):
        refs = {c.table.lower() for e in tree.expressions for c in e.find_all(exp.Column)}
        tables = tables_of(tree)
        if len(refs) == 1 and len(tables) > 1 and not tree.args.get("group"):
            alias = next(iter(refs))
            table = next((t for t in tables if t.alias_or_name.lower() == alias), None)
            sm = schema_map(schema)
            primary = [c["name"] for c in sm.get(table.name.lower() if table else "", {}).get("columns", []) if c["pk"]]
            if table is not None and len(primary) == 1:
                sub = tree.copy(); sub.set("expressions", [exp.column(primary[0], table=alias)])
                sub.set("order", None); sub.set("limit", None)
                outer = tree.copy(); outer.set("from", exp.From(this=table.copy())); outer.set("joins", [])
                outer.set("where", exp.Where(this=exp.In(this=exp.column(primary[0], table=alias),
                                                        query=exp.Subquery(this=sub))))
                result.append((outer, 5, "entity-aggregate"))

    order = tree.args.get("order")
    if order:
        desc = bool(re.search(r"\b(descending|decreasing|most|largest|highest|greatest|maximum|latest|newest|last|longest)\b", q))
        asc = bool(re.search(r"\b(ascending|increasing|least|smallest|lowest|minimum|earliest|alphabetical|shortest)\b", q))
        if 'oldest' in q:
            if any('age' in c.name.lower() for c in order.find_all(exp.Column)):desc=True
            else:asc=True
        desired = desc and not asc
        c = tree.copy()
        modified = False
        for item in c.args["order"].expressions:
            if bool(item.args.get("desc")) != desired:
                item.set("desc", desired); item.set("nulls_first", not desired); modified = True
        if modified:
            result.append((c, 4 if desc or asc else 1, "direction"))
    # The course reference commonly groups by displayed category names.
    if tree.args.get("group"):
        nonagg = [e.this.copy() if isinstance(e, exp.Alias) else e.copy() for e in tree.expressions
                  if not any(isinstance(x, exp.AggFunc) for x in e.walk())]
        if nonagg:
            c = tree.copy(); c.set("group", exp.Group(expressions=nonagg))
            if key(c.sql(dialect="sqlite")) != key(tree.sql(dialect="sqlite")):
                result.append((c, 0, "display-group"))

    order_is_category = (not order or all(bare(item.this) in {bare(e) for e in tree.expressions}
                                         for item in order.expressions))
    if not tree.args.get("group") and order_is_category and re.search(r"most common|least common|most frequent|number of|number that|number.*each", q):
        nonagg = [e.copy() for e in tree.expressions if not any(isinstance(x, exp.AggFunc) for x in e.walk())]
        if nonagg and (order or "common" in q):
            c = tree.copy(); c.set("group", exp.Group(expressions=nonagg))
            descending = not bool(re.search(r"least|fewest|lowest|smallest", q))
            c.set("order", exp.Order(expressions=[exp.Ordered(this=exp.Count(this=exp.Star()),
                                                               desc=descending, nulls_first=not descending)]))
            if any(s in q for s in ("most", "least", "highest", "lowest")):
                c.set("limit", exp.Limit(expression=exp.Literal.number(1)))
            result.append((c, 7, "frequency"))
    if order and not tree.args.get("group") and re.search(r"most|least|highest|lowest", q):
        nonagg = [e.copy() for e in tree.expressions if not any(isinstance(x, exp.AggFunc) for x in e.walk())]
        if nonagg:
            c = tree.copy(); c.set("group", exp.Group(expressions=nonagg))
            for ordered in c.args["order"].expressions:
                if isinstance(ordered.this, exp.Column):
                    ordered.set("this", exp.Sum(this=ordered.this.copy()))
            result.append((c, -3, "grouped-total"))

    where = tree.args.get("where")
    if where:
        conditions = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
        for index, condition in enumerate(conditions):
            cols = list(condition.find_all(exp.Column))
            if isinstance(condition, exp.Not) and isinstance(condition.this, exp.Is) and isinstance(condition.this.expression, exp.Null):
                column = condition.this.this
                if isinstance(column, exp.Column) and re.search(r"logged|login|enabled|active",column.name,re.I) and "null" not in q:
                    c = tree.copy()
                    for node in c.args["where"].walk():
                        if node.sql() == condition.sql():
                            node.replace(exp.EQ(this=column.copy(),expression=exp.Literal.number(0 if "not " in q else 1)));break
                    result.append((c, 7, "boolean-state"))
            # Remove unrequested boolean/non-null restrictions, retaining joins.
            if isinstance(condition, exp.Not) or any(isinstance(n, exp.Boolean) for n in condition.walk()):
                field = " ".join(c.name for c in cols).lower()
                anti = bool(re.search(r"\b(no|not|without|never|don't|doesn't)\b", q))
                if "null" not in q and ("win" in field and "win" not in q or
                                        "null" in condition.sql().lower() and not anti):
                    rest = [x.copy() for i, x in enumerate(conditions) if i != index]
                    c = tree.copy(); c.set("where", exp.Where(this=exp.and_(*rest)) if rest else None)
                    result.append((c, 3, "unrequested-filter"))
        if re.search(r"\bboth\b", q):
            for condition in where.find_all(exp.In):
                values = condition.expressions
                if len(values) == 2:
                    branches = []
                    for value in values:
                        c = tree.copy()
                        for target in c.args["where"].find_all(exp.In):
                            if target.sql() == condition.sql():
                                target.replace(exp.EQ(this=target.this.copy(), expression=value.copy())); break
                        c.set("distinct", None); c.set("order", None); c.set("limit", None)
                        branches.append(c)
                    result.append((exp.Intersect(this=branches[0], expression=branches[1], distinct=True), 10, "both"))
        # Anti-selection on projected values rather than individual joined rows.
        if re.search(r"\b(not|no|without|never|don't|do not|does not)\b", q):
            for neq in where.find_all(exp.NEQ):
                if not isinstance(neq.expression, exp.Literal):
                    continue
                right = tree.copy()
                for node in right.args["where"].find_all(exp.NEQ):
                    if node.sql() == neq.sql():
                        node.replace(exp.EQ(this=node.this.copy(), expression=node.expression.copy())); break
                refs = {col.table.lower() for e in tree.expressions for col in e.find_all(exp.Column)}
                if len(refs) != 1:
                    continue
                table = next((t for t in tables_of(tree) if t.alias_or_name.lower() in refs), None)
                if table is None:
                    continue
                left = exp.Select(expressions=[e.copy() for e in tree.expressions],
                                  **{"from": exp.From(this=table.copy())})
                right.set("order", None); right.set("limit", None)
                result.append((exp.Except(this=left, expression=right, distinct=True), 5, "anti-set"))
    return result


def generate(observation, schema, hints):
    headers = observation["example"]["columns"]
    question = observation["task"]["question"]
    proposals = {}
    def add(tree, score, reason):
        if tree is None:
            return
        sql = tree.sql(dialect="sqlite")
        if len(sql.encode()) > 16000:
            return
        identity = key(sql)
        # Exact output column positions and expressions are useful public input.
        if isinstance(tree, exp.Select):
            if len(tree.expressions) != len(headers):
                score -= 40
            else:
                expected = []
                for h in headers:
                    try: expected.append(bare(sqlglot.parse_one(h, read="sqlite")))
                    except (sqlglot.errors.SqlglotError, ValueError): expected.append(h.lower())
                actual = [bare(e) for e in tree.expressions]
                score += sum(a == b for a, b in zip(actual, expected)) * 2
        if identity not in proposals or score > proposals[identity]["score"]:
            proposals[identity] = {"sql": sql, "score": score, "reason": reason}
    sources = [(observation["issue_sql"], 10, "draft")]
    frequency = Counter(key(sql) for sql in hints if isinstance(sql, str))
    sources += [(sql, 15 + frequency[key(sql)] / 2, "hint") for sql in hints if isinstance(sql, str)]
    seeds = []
    for sql, score, reason in sources:
        tree = parse(sql)
        if tree is None:
            continue
        add(tree, score, reason)
        aligned = align_projection(tree, headers, schema)
        if aligned is not None:
            add(aligned, score, reason + "+projection")
            if observation.get("ordered") and isinstance(aligned, exp.Select) and not aligned.args.get("order"):
                aggregate = next((e for item in tree.expressions for e in item.find_all(exp.AggFunc)
                                  if isinstance(e, (exp.Max, exp.Min))), None)
                q = question.lower()
                if aggregate is not None and not any(isinstance(e, exp.AggFunc) for item in aligned.expressions for e in item.walk()):
                    ordered = aligned.copy()
                    descending = isinstance(aggregate, exp.Max)
                    ordered.set("order", exp.Order(expressions=[exp.Ordered(this=aggregate.this.copy(),
                                                   desc=descending, nulls_first=not descending)]))
                    ordered.set("limit", exp.Limit(expression=exp.Literal.number(1)))
                    add(ordered, score + 5, reason + "+extreme-order")
                elif re.search(r"\b(ascending|descending|alphabetical|highest|lowest)\b", q) and len(aligned.expressions) == 1:
                    ordered = aligned.copy()
                    descending = bool(re.search(r"descending|highest", q))
                    ordered.set("order", exp.Order(expressions=[exp.Ordered(this=aligned.expressions[0].copy(),
                                                    desc=descending, nulls_first=not descending)]))
                    if re.search(r"highest|lowest", q):
                        ordered.set("limit", exp.Limit(expression=exp.Literal.number(1)))
                    add(ordered, score + 4, reason + "+explicit-order")
            seeds.append((aligned, score, reason + "+projection"))
        seeds.append((tree, score, reason))
    seen_seeds = set()
    for tree, score, reason in seeds:
        identity = key(tree.sql(dialect="sqlite"))
        if identity in seen_seeds:
            continue
        seen_seeds.add(identity)
        transformations = relational_variants(tree, question, headers, schema)
        for c, bonus, tag in transformations:
            add(c, score + bonus, reason + "+" + tag)
            # Compose structural repairs with projection, row-count and join fixes.
            aligned = align_projection(c, headers, schema)
            if aligned is not None:
                add(aligned, score + bonus, reason + "+" + tag + "+projection")
            if isinstance(c, exp.Select):
                if invalid_references(c,schema):
                    fixed=rebuild_joins(c,schema)
                    if fixed is not None:add(fixed,score+bonus+3,reason+"+"+tag+"+schema-join")
                star = count_stars(c)
                if star is not None:
                    add(star, score + bonus + 1, reason + "+" + tag + "+row-count")
                for pruned, pb in unused_join_prunes(star or c, question, schema):
                    add(pruned, score + bonus + pb, reason + "+" + tag + "+prune")
    return sorted(proposals.values(), key=lambda c: (-c["score"], len(c["sql"])))


def literal_sites(tree, schema):
    sm = schema_map(schema)
    for node in tree.walk():
        pairs = []
        if isinstance(node, (exp.EQ, exp.NEQ, exp.Like)) and isinstance(node.this, exp.Column):
            pairs = [(node.this, node.expression)]
        elif isinstance(node, exp.In) and isinstance(node.this, exp.Column):
            pairs = [(node.this, value) for value in node.expressions]
        for column, literal in pairs:
            if not isinstance(literal, exp.Literal) or not literal.is_string:
                continue
            select = column.find_ancestor(exp.Select)
            if select is None:
                continue
            active = {t.alias_or_name.lower(): t.name.lower() for t in tables_of(select)}
            physical = active.get(column.table.lower(), column.table.lower())
            if not physical:
                choices = [t for t in active.values() if t in sm and column.name.lower() in column_names(sm[t])]
                if len(choices) == 1:
                    physical = choices[0]
            if physical in sm and column.name.lower() in column_names(sm[physical]):
                yield column, literal, physical


def make_probe(proposals, schema, probed):
    sm = schema_map(schema)
    for proposal in proposals:
        tree = parse(proposal["sql"])
        if tree is None:
            continue
        for column, literal, physical in literal_sites(tree, schema):
            if physical in probed:
                continue
            names = [c["name"] for c in sm[physical]["columns"] if any(x in c["type"].lower() for x in ("text", "char", "varchar"))]
            if column.name.lower() not in {x.lower() for x in names}:
                names.insert(0, column.name)
            names = sorted(names, key=lambda n: n.lower() != column.name.lower())[:8]
            projected = {c.name.lower() for item in tree.find_all(exp.Select)
                         for expression in item.expressions for c in expression.find_all(exp.Column)}
            if column.name.lower() not in projected:
                names = [column.name]
            query = exp.Select(expressions=[exp.column(n, quoted=True) for n in names],
                               distinct=exp.Distinct(), **{"from":exp.From(this=exp.to_table(sm[physical]["name"]))})
            query.set("limit", exp.Limit(expression=exp.Literal.number(8)))
            return physical, query.sql(dialect="sqlite")
    return None


def grounded_variants(proposals, schema, physical, feedback, numeric_prefix=False):
    if not feedback.get("ok"):
        return []
    values = []
    for index, name in enumerate(feedback["columns"]):
        for row in feedback["rows"]:
            if isinstance(row[index], (str, int, float)):
                values.append((name, str(row[index])))
    def similarity(a, b):
        a, b = a.strip("% ").lower(), b.strip().lower()
        if a == b:
            return 1.0
        aliases = {"masters":"ma", "master":"ma", "nomination":"nominated"}
        if aliases.get(a) == b:
            return .98
        wa, wb = set(re.findall(r"\w+", a)), set(re.findall(r"\w+", b))
        if len(a)>3 and not a.isdigit() and wa and wa <= wb:
            return .85
        return difflib.SequenceMatcher(None, a, b).ratio() if len(a) > 3 else 0
    generated = []
    for proposal in proposals:
        tree = parse(proposal["sql"])
        if tree is None:
            continue
        edits = []
        for column, literal, table in literal_sites(tree, schema):
            if table != physical:
                continue
            choices = []
            for name, value in values:
                sim = similarity(literal.this, value)
                same_field = name.lower() == column.name.lower()
                if numeric_prefix and same_field and literal.this.isdigit() and set(re.findall(r'\d+',value))=={literal.this}:
                    if words(value) and words(value)<=words(column.name):sim=.98
                cross_allowed = len(literal.this)>3 and literal.this.lower() not in ('true','false','yes','no') and sim==1
                if sim >= .72 and (same_field or cross_allowed):
                    choices.append((sim + (.05 if name.lower() == column.name.lower() else 0), name, value))
            if not choices:
                same_values=[v for n,v in values if n.lower()==column.name.lower() and any(c.isalpha() for c in v)]
                styles=Counter('upper' if v.isupper() else 'lower' if v.islower() else 'title' if v.istitle() else 'mixed' for v in same_values)
                if styles and len(same_values)>=2 and not (literal.this.isupper() and len(literal.this)<=3):
                    style,count=styles.most_common(1)[0]
                    if count/len(same_values)>=.75 and style in ('upper','lower','title'):
                        corrected=getattr(literal.this,style)()
                        if corrected!=literal.this:edits.append((column,literal,column.name,corrected))
                continue
            _, name, value = max(choices)
            if name.lower() != column.name.lower() or value != literal.this:
                edits.append((column, literal, name, value))
        if not edits:
            continue
        for column, literal, name, value in edits:
            column.set("this", exp.to_identifier(name))
            literal.set("this", value)
        generated.append({"sql":tree.sql(dialect="sqlite"),"score":proposal["score"] + 12,"reason":proposal["reason"]+"+grounded-value"})
    return generated


class AdvancedAgent:
    def __init__(self, config):
        self.config = config
        self.proposals = None
        self.probed = set()
        self.pending_probe = None
        self.handled_errors=set()
        self.weights = None
        self.context_weights=None
        if config.get("ranker"):
            self.weights = load_ranker(config["ranker"])

    def rank(self, observation, schema, hints):
        if self.weights is not None:
            from ranking import features,predict
            for p in self.proposals:
                if p.get('rescue') is not None:continue
                p.setdefault("manual_score",p["score"])
                original_score=p["score"];p["score"]=p["manual_score"]
                values=features(p,observation,schema,hints)
                p["score"]=predict(self.weights,values)
                if self.config.get('memory'):
                    if self.context_weights is None:
                        from memory_rank import context
                        self.context_weights=context(self.config['memory'],observation['task']['question'],observation['task']['id'])
                    p['score']+=self.config.get('memory_weight',3)*sum(self.context_weights.get(k,0)*v for k,v in values.items())
        self.place_rescues()
        self.proposals.sort(key=lambda p:(-p["score"],len(p["sql"])))

    def place_rescues(self):
        # Rescue rewrites are slotted directly below the best-ranked ordinary proposal.
        rescues=[p for p in self.proposals if p.get('rescue') is not None]
        if not rescues:return
        ordinary=sorted((p['score'] for p in self.proposals if p.get('rescue') is None),reverse=True)
        after=self.config.get('rescue_after',1)
        anchor=ordinary[min(after,len(ordinary))-1] if ordinary else 0.0
        for p in rescues:p['score']=anchor-1e-9*(p['rescue']+1)

    def add_rescues(self,observation,schema):
        if not self.config.get('rescue') or observation['example']['row_count']==0:return
        from rescue import rescue
        ordinary=[p for p in self.proposals if p.get('rescue') is None]
        found=rescue(ordinary,observation,schema,limit=self.config.get('rescue_limit',2),
                     disabled=tuple(self.config.get('rescue_disabled',())))
        for index,(sql,name) in enumerate(found):
            self.proposals.append({'sql':sql,'score':15,'manual_score':15,'reason':'rescue-'+name,'rescue':index})
        if found:
            self.place_rescues()
            self.proposals.sort(key=lambda p:(-p["score"],len(p["sql"])))

    def act(self, observation):
        history = observation["history"]
        if not history:
            return {"tool": "check", "sql": observation["issue_sql"]}
        schema = next((h["observation"] for h in history if h["tool"] == "schema"), None)
        if schema is None:
            return {"tool": "schema"}
        hints = next((h["observation"] for h in history if h["tool"] == "repair_hint"), None)
        if hints is None:
            return {"tool": "repair_hint"}
        if self.proposals is None:
            self.proposals = generate(observation, schema, hints)
            self.rank(observation,schema,hints)
            self.add_rescues(observation,schema)
        if self.pending_probe is not None and history[-1]["tool"] == "execute":
            raw=[{**p,"score":p.get("manual_score",p["score"])} for p in self.proposals]
            if isinstance(self.pending_probe,dict):
                from binding import variants as binding_variants
                extra=binding_variants(raw,schema,self.pending_probe,history[-1]['observation'])
            else:extra = grounded_variants(raw, schema, self.pending_probe, history[-1]["observation"],self.config.get('ground_numeric',False))
            combined = {key(p["sql"]):p for p in self.proposals}
            for p in extra:
                identity = key(p["sql"])
                if identity not in combined or p["score"] > combined[identity]["score"]:
                    combined[identity] = p
            self.proposals = sorted(combined.values(),key=lambda p:(-p["score"],len(p["sql"])))
            self.rank(observation,schema,hints)
            self.pending_probe = None
        error_events=history if self.config.get('feedback_repairs',False) else history[-1:]
        for event in error_events:
            if event['tool']!='check' or not event['observation'].get('error'):continue
            identity=(event['sql'],str(event['observation']['error']))
            if identity not in self.handled_errors:
                self.handled_errors.add(identity)
                from errors import repairs
                base=next((p for p in self.proposals if key(p['sql'])==key(event['sql'])),{'manual_score':15,'reason':'feedback'})
                added=repairs(event['sql'],event['observation']['error'],schema)
                known={key(p['sql']) for p in self.proposals}
                for sql in added:
                    if key(sql) not in known:
                        self.proposals.append({'sql':sql,'score':base.get('manual_score',base.get('score',15))+6,
                                               'reason':base['reason']+'+tool-error'})
                if added:self.rank(observation,schema,hints)
                if (added and event is history[-1] and observation['remaining']
                        and str(event['observation']['error'].get('message','')).startswith('ambiguous column')
                        and key(added[0]) not in {key(h['sql']) for h in history if h['tool']=='check'}):
                    # Qualifying an ambiguous name is a near-certain repair: verify it at once.
                    return {'tool':'check','sql':added[0]}
        scores = {key(p["sql"]): p["score"] for p in self.proposals}
        checks = [h for h in history if h["tool"] == "check"]
        checked = {key(h["sql"]): h for h in checks}
        passing = [h for h in checks if h["observation"].get("matches_example")]
        rescue_keys={key(p['sql']) for p in self.proposals if p.get('rescue') is not None}
        if rescue_keys:
            if any(key(h['sql']) not in rescue_keys for h in passing):
                # An ordinary proposal already reproduces the example: rescues stand down.
                self.proposals=[p for p in self.proposals if p.get('rescue') is None or key(p['sql']) in checked]
                scores = {key(p["sql"]): p["score"] for p in self.proposals}
            elif not passing and observation["remaining"] and len(checks)>=1+self.config.get('rescue_after',1):
                pending=[p for p in self.proposals if p.get('rescue') is not None and key(p['sql']) not in checked]
                if pending:
                    return {"tool":"check","sql":min(pending,key=lambda p:p['rescue'])["sql"]}
        best = max(passing, key=lambda h: scores.get(key(h["sql"]), -100)) if passing else None
        candidates = [p for p in self.proposals if key(p["sql"]) not in checked]
        uninformative=(observation["example"]["row_count"]==0 or
                       self.config.get('probe_zero',True) and all(v in (0,None) for row in observation['example']['rows'] for v in row))
        if self.config.get('use_probe',True) and observation["remaining"] >= 2 and len(checks) >= 2 and not self.probed and (
                not passing or uninformative):
            if self.config.get('probe_binding',False):
                from binding import probe as binding_probe
                pending=binding_probe(self.proposals,schema,codes_only=self.config['probe_binding']=='codes')
                if pending is not None:
                    self.probed.add(pending['identity']);self.pending_probe=pending
                    return {'tool':'execute','sql':pending['sql']}
            probe = make_probe(self.proposals, schema, self.probed)
            if probe is not None:
                physical, sql = probe
                self.probed.add(physical)
                self.pending_probe = physical
                return {"tool":"execute","sql":sql}
        if best and (not candidates or scores.get(key(best["sql"]), -100) >= candidates[0]["score"]):
            return {"tool": "submit", "sql": best["sql"]}
        if observation["remaining"] and candidates:
            return {"tool": "check", "sql": candidates[0]["sql"]}
        if best:
            return {"tool": "submit", "sql": best["sql"]}
        expected = observation["example"]
        def rank(h):
            f = h["observation"]
            return (bool(f["ok"]), len(f["columns"]) == len(expected["columns"]),
                    -abs(f["row_count"] - expected["row_count"]), scores.get(key(h["sql"]), -100))
        return {"tool": "submit", "sql": max(checks, key=rank)["sql"]}


@lru_cache(maxsize=8)
def load_ranker(name):
    model=json.loads((Path(__file__).parent/name).read_text())
    return model.get("weights",model)

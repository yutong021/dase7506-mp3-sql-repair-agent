"""General relational and quantifier rewrites developed from training examples."""
import re
from sqlglot import exp
from advanced import (tables_of,columns_of,schema_map,column_names,words,bare,
                      fk_graph,unused_join_prunes,parse)


def extra_variants(tree,question,headers,schema):
    if not isinstance(tree,exp.Select):return []
    q=question.lower();sm=schema_map(schema);tables=tables_of(tree)
    aliases={t.alias_or_name.lower():t.name.lower() for t in tables}
    results=[]
    from planner import plans
    results.extend(plans(tree,question,headers,schema))
    from values import normalized
    norm=normalized(tree,schema)
    if norm is not None:results.append((norm,2,'categorical-normalization'))
    if any(j.args.get('side') for j in tree.args.get('joins',[])) and not re.search(r'\bnot\b|\bno\b|without|never',q):
        c=tree.copy()
        for join in c.args.get('joins',[]):join.set('side',None)
        results.append((c,0,'inner-relation'))
    # Ambiguous output names and predicates need alternative column ownership.
    allcols=columns_of(tree)
    for index,column in enumerate(allcols):
        if column.find_ancestor(exp.Group,exp.Order,exp.Having):continue
        if column.parent and isinstance(column.parent,exp.Count):continue
        for alias,physical in aliases.items():
            if alias==column.table.lower() or physical not in sm:continue
            if column.name.lower() not in column_names(sm[physical]):continue
            c=tree.copy();target=columns_of(c)[index]
            target.set('table',exp.to_identifier(alias))
            results.append((c,0,'column-owner'))
    group=tree.args.get('group');order=tree.args.get('order')
    if tree.args.get('limit') and not re.search(r'\btop\b|\bmost\b|\bleast\b|\bhighest\b|\blowest\b|\blargest\b|\bsmallest\b|\blatest\b|\bearliest\b|\bmaximum\b|\bminimum\b|\bfirst\b|\blast\b|\boldest\b|\byoungest\b|\b\d+\b',q):
        c=tree.copy();c.set('limit',None);results.append((c,2,'unrequested-limit'))
    if group:
        refs={col.table.lower() for e in tree.expressions for col in e.find_all(exp.Column)}
        for alias in refs:
            physical=aliases.get(alias)
            if physical not in sm:continue
            primary=[col['name'] for col in sm[physical]['columns'] if col['pk']]
            if len(primary)==1:
                c=tree.copy();c.set('group',exp.Group(expressions=[exp.column(primary[0],table=alias)]))
                results.append((c,0,'entity-group'))
        having=tree.args.get('having')
        if having and any(isinstance(n,exp.Subquery) for n in having.walk()) and re.search(r'least|fewest|most|greatest',q):
            c=tree.copy();c.set('having',None)
            desc=not bool(re.search(r'least|fewest|lowest|smallest',q))
            c.set('order',exp.Order(expressions=[exp.Ordered(this=exp.Count(this=exp.Star()),desc=desc,nulls_first=not desc)]))
            c.set('limit',exp.Limit(expression=exp.Literal.number(1)))
            results.append((c,4,'group-extreme'))
    if order and not tree.args.get('limit') and re.search(r'\b(most|least|highest|lowest|maximum|minimum|greatest|fewest)\b',q):
        c=tree.copy();c.set('limit',exp.Limit(expression=exp.Literal.number(1)))
        results.append((c,5,'extreme-limit'))
    if order and group and re.search(r'number of times|most often|most frequent|number of records',q):
        c=tree.copy();desc=not bool(re.search(r'least|fewest',q))
        c.set('order',exp.Order(expressions=[exp.Ordered(this=exp.Count(this=exp.Star()),desc=desc,nulls_first=not desc)]))
        results.append((c,5,'occurrence-count'))
    where=tree.args.get('where')
    anti=bool(re.search(r'\b(not|no|without|never)\b|don.t|doesn.t',q))
    if where:
        conditions=list(where.this.flatten()) if isinstance(where.this,exp.And) else [where.this]
        for i,condition in enumerate(conditions):
            if isinstance(condition,(exp.GT,exp.GTE,exp.LT,exp.LTE)) and isinstance(condition.expression,exp.Literal) and not condition.expression.is_string:
                c=tree.copy();target=list(c.args['where'].this.flatten())[i] if isinstance(c.args['where'].this,exp.And) else c.args['where'].this
                classes={exp.GT:exp.GTE,exp.GTE:exp.GT,exp.LT:exp.LTE,exp.LTE:exp.LT}
                target.replace(classes[type(condition)](this=target.this.copy(),expression=target.expression.copy()))
                results.append((c,-1,'inclusive-boundary'))
                if not group and ('total' in q or 'sum' in q or 'average' in q):
                    nonagg=[e.copy() for e in tree.expressions if not any(isinstance(n,exp.AggFunc) for n in e.walk())]
                    if nonagg:
                        c=tree.copy();rest=[v.copy() for j,v in enumerate(conditions) if j!=i]
                        c.set('where',exp.Where(this=exp.and_(*rest)) if rest else None)
                        fn=exp.Avg if 'average' in q else exp.Sum
                        agg=fn(this=condition.this.copy())
                        c.set('group',exp.Group(expressions=nonagg))
                        c.set('having',exp.Having(this=type(condition)(this=agg.copy(),expression=condition.expression.copy())))
                        if c.args.get('order'):
                            for n in c.args['order'].find_all(exp.Column):
                                if bare(n)==bare(condition.this):n.replace(agg.copy())
                        results.append((c,5,'aggregate-filter'))
            # A maximum/minimum scalar predicate also has a top-one ordering form.
            if isinstance(condition,exp.EQ) and isinstance(condition.expression,exp.Subquery):
                sub=condition.expression.this
                aggregate=next(sub.find_all(exp.Max),None) or next(sub.find_all(exp.Min),None)
                if aggregate is not None and re.search(r'most|least|highest|lowest|greatest|largest|smallest|maximum|minimum',q):
                    c=tree.copy();rest=[v.copy() for j,v in enumerate(conditions) if j!=i]
                    c.set('where',exp.Where(this=exp.and_(*rest)) if rest else None)
                    desc=isinstance(aggregate,exp.Max)
                    c.set('order',exp.Order(expressions=[exp.Ordered(this=condition.this.copy(),desc=desc,nulls_first=not desc)]))
                    c.set('limit',exp.Limit(expression=exp.Literal.number(1)))
                    results.append((c,3,'scalar-extreme'))
            # Quantifier reduction is executable SQLite, unlike > ALL (...).
            if isinstance(condition,(exp.GT,exp.GTE,exp.LT,exp.LTE)) and isinstance(condition.this,exp.Column):
                rhs=condition.expression
                inner=rhs.this if isinstance(rhs,(exp.All,exp.Any,exp.Subquery)) else None
                universal=bool(re.search(r'\ball\b|\bevery\b',q))
                if isinstance(inner,exp.Select) and len(inner.expressions)==1 and isinstance(inner.expressions[0],exp.Column):
                    greater=isinstance(condition,(exp.GT,exp.GTE));fn=exp.Max if greater==universal else exp.Min
                    sub=inner.copy();sub.set('expressions',[fn(this=inner.expressions[0].copy())])
                    sub.set('group',None);sub.set('order',None);sub.set('limit',None)
                    inner_aliases={t.alias_or_name.lower() for t in tables_of(sub)}
                    for col in columns_of(sub):
                        if col.table.lower() not in inner_aliases:col.set('table',None)
                    c=tree.copy();outer_cond=list(c.args['where'].this.flatten())[i] if isinstance(c.args['where'].this,exp.And) else c.args['where'].this
                    outer_cond.set('expression',exp.Subquery(this=sub))
                    results.append((c,6,'quantifier'))
                    role=re.search(r'\bevery\s+([a-z]+)',q)
                    parent=aliases.get(condition.this.table.lower())
                    if parent is None and len(tables)==1:parent=tables[0].name.lower()
                    if role and parent in sm:
                        fields=[n for n in column_names(sm[parent]) if n in ('job','occupation','profession','role')]
                        if fields:
                            sub=exp.Select(expressions=[fn(this=exp.column(condition.this.name))],
                                           **{'from':exp.From(this=exp.to_table(sm[parent]['name']))})
                            sub.set('where',exp.Where(this=exp.EQ(this=exp.column(fields[0]),expression=exp.Literal.string(role.group(1)))))
                            c=tree.copy();target=list(c.args['where'].this.flatten())[i] if isinstance(c.args['where'].this,exp.And) else c.args['where'].this
                            target.set('expression',exp.Subquery(this=sub));results.append((c,8,'role-quantifier'))
            if not anti and isinstance(condition,exp.EQ) and isinstance(condition.expression,exp.Literal) and condition.expression.is_string:
                col=condition.this;lit=condition.expression.this
                if isinstance(col,exp.Column) and not (words(col.name)&words(q)) and not re.search(r'["\']'+re.escape(lit)+r'["\']',question,re.I):
                    rest=[v.copy() for j,v in enumerate(conditions) if j!=i]
                    c=tree.copy();c.set('where',exp.Where(this=exp.and_(*rest)) if rest else None)
                    results.append((c,-2,'weak-filter'))
        if 'both' in q:
            quoted=re.findall(r'"([^"\n]+)"|\x27([^\x27\n]+)\x27',question)
            values=[a or b for a,b in quoted]
            literal_columns=[n.this for n in where.find_all(exp.EQ) if isinstance(n.this,exp.Column) and isinstance(n.expression,exp.Literal)]
            if len(values)==2 and literal_columns:
                col=literal_columns[0];branches=[]
                for value in values:
                    c=tree.copy();c.set('where',exp.Where(this=exp.EQ(this=col.copy(),expression=exp.Literal.string(value))))
                    c.set('order',None);c.set('limit',None);c.set('distinct',None);branches.append(c)
                results.append((exp.Intersect(this=branches[0],expression=branches[1],distinct=True),8,'both-predicates'))
        if re.search(r'either.+\bor\b.+\bbut\b',q) and isinstance(where.this,exp.And):
            for membership in where.find_all(exp.In):
                if len(membership.expressions)!=2:continue
                values=sorted(membership.expressions,key=lambda v:q.find(v.this) if isinstance(v,exp.Literal) else 10000)
                left=tree.copy();left.set('where',exp.Where(this=exp.EQ(this=membership.this.copy(),expression=values[0].copy())))
                right=tree.copy()
                for node in right.args['where'].find_all(exp.In):
                    node.replace(exp.EQ(this=node.this.copy(),expression=values[1].copy()));break
                results.append((exp.Union(this=left,expression=right,distinct=True),5,'either-branches'))

    if anti:
        refs={c.table.lower() for e in tree.expressions for c in e.find_all(exp.Column)}
        parent_table=next((t for t in tables if t.alias_or_name.lower() in refs),None) if len(refs)==1 else (tables[0] if len(tables)==1 else None)
        if parent_table is not None and not any(isinstance(n,exp.AggFunc) for e in tree.expressions for n in e.walk()):
            alias=parent_table.alias_or_name
            left=exp.Select(expressions=[e.copy() for e in tree.expressions],**{'from':exp.From(this=parent_table.copy())})
            if where and any(isinstance(n,exp.Is) and isinstance(n.expression,exp.Null) for n in where.walk()) and tree.args.get('joins'):
                right=tree.copy();right.set('where',None);right.set('group',None);right.set('having',None);right.set('order',None);right.set('limit',None)
                for join in right.args.get('joins',[]):join.set('side',None)
                results.append((exp.Except(this=left.copy(),expression=right,distinct=True),2,'anti-join-set'))
            # A predicate on the parent category excludes that entire value.
            if where:
                for node in where.walk():
                    if not isinstance(node,(exp.GT,exp.GTE,exp.LT,exp.LTE,exp.EQ)):continue
                    if not isinstance(node.this,exp.Column) or not isinstance(node.expression,exp.Literal):continue
                    if parent_table.name.lower() not in sm or node.this.name.lower() not in column_names(sm[parent_table.name.lower()]):continue
                    pred=node.copy()
                    for col in pred.find_all(exp.Column):col.set('table',exp.to_identifier(alias))
                    right=left.copy();right.set('where',exp.Where(this=pred))
                    results.append((exp.Except(this=left.copy(),expression=right,distinct=True),1,'anti-category'))
            graph=fk_graph(schema);root=parent_table.name.lower();qw=words(q)
            for other,lc,rc in graph.get(root,[]):
                if not (words(other)&qw - {'of','in','the'}):continue
                right=left.copy()
                right.set('joins',[exp.Join(this=exp.to_table(sm[other]['name']),on=exp.EQ(this=exp.column(lc,table=alias),expression=exp.column(rc,table=sm[other]['name'])))])
                results.append((exp.Except(this=left.copy(),expression=right,distinct=True),3,'anti-relation'))

    if len(headers)==1 and len(tables)>=2 and not where and not group and not re.search(r'\bboth\b',q):
        header=headers[0]
        eligible=[t for t in tables if t.name.lower() in sm and header.lower() in column_names(sm[t.name.lower()]) and words(t.name)&words(q)]
        if len(eligible)>=2:
            branches=[exp.Select(expressions=[exp.column(header)],**{'from':exp.From(this=exp.to_table(t.name))}) for t in eligible[:2]]
            results.append((exp.Union(this=branches[0],expression=branches[1],distinct=True),4,'entity-union'))
    return results

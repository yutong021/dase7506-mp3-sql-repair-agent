"""Schema-grounded alternative plans; no task-specific identifiers or answers."""
import re
from sqlglot import exp
from advanced import (tables_of,columns_of,schema_map,column_names,words,bare,
                      fk_graph,rebuild_joins,invalid_references)


def plans(tree,question,headers,schema):
    if not isinstance(tree,exp.Select):return []
    result=[];q=question.lower();qw=words(q);sm=schema_map(schema);tables=tables_of(tree)
    aliases={t.alias_or_name.lower():t.name.lower() for t in tables}
    where=tree.args.get('where');group=tree.args.get('group')
    output_columns=[c for e in tree.expressions for c in e.find_all(exp.Column)]
    output_aliases={c.table.lower() for c in output_columns}
    # Field disambiguation may require introducing a relation through its FK path.
    for index,column in enumerate(columns_of(tree)):
        if not isinstance(column.parent,(exp.EQ,exp.NEQ,exp.GT,exp.GTE,exp.LT,exp.LTE,exp.In)):continue
        parent=column.parent
        literal=parent.expression if not isinstance(parent,exp.In) else (parent.expressions[0] if parent.expressions else None)
        if not isinstance(literal,exp.Literal):continue
        physical=aliases.get(column.table.lower(),column.table.lower())
        meta=sm.get(physical,{})
        dtype=next((c['type'].lower() for c in meta.get('columns',[]) if c['name'].lower()==column.name.lower()),'')
        mismatch=literal.is_string and not re.fullmatch(r'[-+\d.]+',literal.this) and any(t in dtype for t in ('int','real','numeric','decimal'))
        choices=[]
        for target,tm in sm.items():
            table_match=len(words(target)&qw-{'the','of','in'})
            for tc in tm['columns']:
                name=tc['name'];same=name.lower()==column.name.lower()
                similarity=len(words(name)&words(column.name))
                if not same and not (mismatch and similarity):continue
                if not same and not any(t in tc['type'].lower() for t in ('text','char')):continue
                if target==physical and name.lower()==column.name.lower():continue
                if not (same and target in aliases.values() or table_match or mismatch):continue
                choices.append((same*2+table_match+similarity,target,name))
        for _,target,name in sorted(choices,reverse=True)[:6]:
            c=tree.copy();col=columns_of(c)[index]
            alias=next((a for a,t in aliases.items() if t==target),sm[target]['name'])
            col.set('table',exp.to_identifier(alias));col.set('this',exp.to_identifier(name))
            rebuilt=rebuild_joins(c,schema)
            if rebuilt is not None:result.append((rebuilt,3 if mismatch else 0,'predicate-binding'))

    # Count rows in the relation named by the requested population.
    if group and not where and any(isinstance(n,exp.Count) for n in tree.walk()) and len(output_aliases)==1:
        root_alias=next(iter(output_aliases));root=aliases.get(root_alias)
        root_table=next((t for t in tables if t.alias_or_name.lower()==root_alias),None)
        if root in sm and root_table is not None:
            for other,meta in sm.items():
                edges=[fk for fk in meta['foreign_keys'] if fk['table'].lower()==root]
                for fk in edges[:2]:
                    c=tree.copy();c.set('from',exp.From(this=root_table.copy()))
                    c.set('joins',[exp.Join(this=exp.to_table(meta['name']),on=exp.EQ(this=exp.column(fk['to'],table=root_alias),expression=exp.column(fk['from'],table=meta['name'])))])
                    for count in c.find_all(exp.Count):count.set('this',exp.Star())
                    primary=[x['name'] for x in sm[root]['columns'] if x['pk']]
                    groups=[exp.column(primary[0],table=root_alias)] if len(primary)==1 else [e.copy() for e in c.expressions if not any(isinstance(n,exp.AggFunc) for n in e.walk())]
                    c.set('group',exp.Group(expressions=groups))
                    result.append((c,2 if words(other)&qw else -2,'count-relation'))
            # A category may itself have repeated records.
            c=tree.copy();c.set('from',exp.From(this=root_table.copy()));c.set('joins',[])
            for count in c.find_all(exp.Count):count.set('this',exp.Star())
            if all(col.table.lower()==root_alias for col in columns_of(c)):
                result.append((c,-3,'category-records'))

    # Stored numerical attributes are alternatives to counting joined records.
    if re.search(r'most|least|largest|smallest|highest|lowest|greatest|latest|recent|top\b|longest|shortest',q) and output_columns:
        root_options=list(tables)
        used={t.name.lower() for t in tables}
        for physical,meta in sm.items():
            if physical not in used and words(physical)&qw and all(c.name.lower() in column_names(meta) for c in output_columns):
                root_options.append(exp.to_table(meta['name']))
        for table in root_options:
            physical=table.name.lower()
            if physical not in sm:continue
            meta=sm[physical];available=column_names(meta)
            if not all(c.name.lower() in available for c in output_columns):continue
            if any(isinstance(n,exp.AggFunc) for e in tree.expressions for n in e.walk()):continue
            for field in meta['columns']:
                overlap=words(field['name'])&qw-{'id','name','of','in','the','year'}
                if re.search(r'recent|latest|earliest|oldest|newest',q) and re.search(r'date|year|time',field['name'],re.I):overlap=overlap|{'temporal'}
                if re.search(r'youngest|oldest',q) and field['name'].lower()=='age':overlap=overlap|{'age'}
                quantitative=any(t in field['type'].lower() for t in ('int','real','numeric','decimal')) or re.search(r'number|num_|total|amount|date|year|salary|score|rate|price|age',field['name'],re.I)
                if not overlap or not quantitative or field['pk']:continue
                c=tree.copy();alias=table.alias_or_name
                if where and any(col.name.lower() not in available for col in where.find_all(exp.Column)):continue
                for col in columns_of(c):col.set('table',exp.to_identifier(alias))
                c.set('from',exp.From(this=table.copy()));c.set('joins',[]);c.set('group',None);c.set('having',None)
                desc=not bool(re.search(r'least|smallest|lowest|earliest|shortest|fewest|youngest',q))
                if 'oldest' in q and field['name'].lower()!='age':desc=False
                c.set('order',exp.Order(expressions=[exp.Ordered(this=exp.column(field['name'],table=alias),desc=desc,nulls_first=not desc)]))
                if not c.args.get('limit'):
                    match=re.search(r'\btop\s+(\d+)\b',q)
                    c.set('limit',exp.Limit(expression=exp.Literal.number(int(match.group(1)) if match else 1)))
                result.append((c,1+min(2,len(overlap)),'stored-metric'))

    # Infer the correct FK projected by NOT IN rather than a similarly named ID.
    if where:
        for condition in where.find_all(exp.In):
            query=condition.args.get('query')
            if not isinstance(condition.this,exp.Column) or not isinstance(query,exp.Subquery) or not isinstance(query.this,exp.Select):continue
            left=condition.this;physical=aliases.get(left.table.lower(),left.table.lower())
            if not physical and len(tables)==1:physical=tables[0].name.lower()
            inner_tables=tables_of(query.this)
            for it in inner_tables:
                for fk in sm.get(it.name.lower(),{}).get('foreign_keys',[]):
                    if fk['table'].lower()!=physical or fk['to'].lower()!=left.name.lower():continue
                    c=tree.copy()
                    for target in c.args['where'].find_all(exp.In):
                        if target.sql()==condition.sql():
                            target.args['query'].this.set('expressions',[exp.column(fk['from'],table=it.alias_or_name)]);break
                    result.append((c,4,'subquery-key'))

    anti=bool(re.search(r'\bnot\b|\bno\b|without|never|don.t|doesn.t',q))
    if anti and len(output_aliases)==1 and not any(isinstance(n,exp.AggFunc) for e in tree.expressions for n in e.walk()):
        root_alias=next(iter(output_aliases));root=aliases.get(root_alias)
        root_table=next((t for t in tables if t.alias_or_name.lower()==root_alias),None)
        if root_table is not None:
            lhs=exp.Select(expressions=[e.copy() for e in tree.expressions],**{'from':exp.From(this=root_table.copy())})
            # Similar relation words such as advise/advisor establish an anti-key.
            if len(tree.expressions)==1 and isinstance(tree.expressions[0],exp.Column):
                for child,meta in sm.items():
                    if child==root or not (words(child)&qw):continue
                    for col in meta['columns']:
                        tokens=words(col['name'])
                        if any(a.startswith(b[:5]) or b.startswith(a[:5]) for a in tokens for b in qw if len(a)>=5 and len(b)>=5):
                            rhs=exp.Select(expressions=[exp.column(col['name'])],**{'from':exp.From(this=exp.to_table(meta['name']))})
                            result.append((exp.Except(this=lhs.copy(),expression=rhs,distinct=True),1,'semantic-anti-key'))
            # Re-express a negative text predicate as a positive excluded set.
            if where:
                for negative in where.find_all(exp.Not):
                    pred=negative.this
                    if isinstance(pred,exp.Like) and isinstance(pred.expression,exp.Literal):
                        rhs=tree.copy();positive=exp.EQ(this=pred.this.copy(),expression=exp.Literal.string(pred.expression.this.strip('%')))
                        rhs.set('where',exp.Where(this=positive));rhs.set('group',None);rhs.set('having',None);rhs.set('order',None);rhs.set('limit',None)
                        for j in rhs.args.get('joins',[]):j.set('side',None)
                        result.append((exp.Except(this=lhs.copy(),expression=rhs,distinct=True),4,'negative-text-set'))
            # A quantitative property of a category can be excluded directly.
            numbers=re.findall(r'\b\d+(?:\.\d+)?\b',q)
            if len(numbers)==1 and root in sm:
                for col in sm[root]['columns']:
                    if not (words(col['name'])&qw-{'id','name','city','country'}):continue
                    cls=exp.GT if re.search(r'more|over|above|greater|bigger',q) else exp.LT if re.search(r'less|below|under|lower',q) else None
                    if cls is None:continue
                    rhs=lhs.copy();rhs.set('where',exp.Where(this=cls(this=exp.column(col['name'],table=root_alias),expression=exp.Literal.number(numbers[0]))))
                    result.append((exp.Except(this=lhs.copy(),expression=rhs,distinct=True),3,'numeric-anti-category'))

    # A grouped filter on a non-key must return all rows of qualifying groups.
    if group and tree.args.get('having') and not any(isinstance(n,exp.AggFunc) for e in tree.expressions for n in e.walk()) and len(tables)==1:
        grouped=[c for c in group.find_all(exp.Column)]
        if len(grouped)==1 and output_columns and bare(grouped[0]) not in {bare(c) for c in output_columns}:
            physical=tables[0].name.lower();meta=sm.get(physical,{})
            if not any(c['name'].lower()==grouped[0].name.lower() and c['pk'] for c in meta.get('columns',[])):
                c=tree.copy();alias=tables[0].alias_or_name;peer='mp3_peer'
                other=tables[0].copy();other.set('alias',exp.TableAlias(this=exp.to_identifier(peer)))
                c.set('joins',[exp.Join(this=other,on=exp.EQ(this=exp.column(grouped[0].name,table=alias),expression=exp.column(grouped[0].name,table=peer)))])
                c.set('group',None);c.set('having',None)
                predicate=exp.NEQ(this=exp.column(output_columns[0].name,table=alias),expression=exp.column(output_columns[0].name,table=peer))
                original=tree.args.get('where')
                c.set('where',exp.Where(this=exp.and_(original.this.copy(),predicate) if original else predicate))
                result.append((c,2,'group-members'))
    return result

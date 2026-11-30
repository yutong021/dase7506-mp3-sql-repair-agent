"""Locate categorical literals through real, bounded database tool feedback."""
import re
from sqlglot import exp
from advanced import parse,key,literal_sites,tables_of,schema_map,words,fk_graph,rebuild_joins

def probe(proposals,schema,codes_only=False):
    sm=schema_map(schema);graph=fk_graph(schema)
    for proposal in proposals:
        tree=parse(proposal['sql'])
        if tree is None:continue
        for column,literal,physical in literal_sites(tree,schema):
            value=literal.this
            if not any(c.isalpha() for c in value) or len(value)>80 or '%' in value:continue
            if codes_only and not any(c.isdigit() for c in value):continue
            # LIKE values describe patterns rather than categorical identities.
            if isinstance(column.parent,exp.Like):continue
            nearby={physical}
            for _ in range(2):nearby|={edge[0] for t in tuple(nearby) for edge in graph.get(t,[])}
            candidates=[]
            for target in nearby:
                for field in sm[target]['columns']:
                    if not any(t in field['type'].lower() for t in ('text','char')):continue
                    overlap=len(words(field['name'])&words(column.name))
                    priority=(target==physical and field['name'].lower()==column.name.lower())*5+overlap
                    candidates.append((priority,target,field['name']))
            branches=[]
            for _,target,field in sorted(candidates,key=lambda c:(-c[0],c[1],c[2]))[:32]:
                quoted=exp.column(field,quoted=True).sql(dialect='sqlite')
                table=exp.to_table(sm[target]['name'],quoted=True).sql(dialect='sqlite')
                branches.append('SELECT '+exp.Literal.string(target).sql()+" AS mp3_relation,"+
                    exp.Literal.string(field).sql()+f' AS mp3_field,MIN({quoted}) AS mp3_value FROM {table} WHERE '+
                    quoted+' = '+exp.Literal.string(value).sql()+' COLLATE NOCASE HAVING COUNT(*)>0')
            if branches:
                sql=' UNION ALL '.join(branches)+' LIMIT 8'
                if len(sql.encode())<=16000:return {'literal':value,'sql':sql,'identity':'binding:'+value}
    return None

def variants(proposals,schema,pending,feedback):
    if not feedback.get('ok') or feedback.get('columns')!=['mp3_relation','mp3_field','mp3_value']:return []
    sm=schema_map(schema);result=[];seen=set()
    for proposal in proposals:
        tree=parse(proposal['sql'])
        if tree is None:continue
        for column,literal,physical in list(literal_sites(tree,schema)):
            if literal.this.lower()!=pending['literal'].lower():continue
            select=column.find_ancestor(exp.Select)
            if select is not tree:continue
            for target,field,value in feedback['rows']:
                if target not in sm or not isinstance(value,str):continue
                if field not in {c['name'] for c in sm[target]['columns']}:continue
                changed=tree.copy();aliases={t.name.lower():t.alias_or_name for t in tables_of(changed)}
                for col,lit,table in literal_sites(changed,schema):
                    if table==physical and col.name.lower()==column.name.lower() and lit.this.lower()==literal.this.lower():
                        col.set('table',exp.to_identifier(aliases.get(target,sm[target]['name'])))
                        col.set('this',exp.to_identifier(field));lit.set('this',value)
                changed=rebuild_joins(changed,schema)
                if changed is None:continue
                sql=changed.sql(dialect='sqlite');identity=key(sql)
                if identity in seen:continue
                seen.add(identity);result.append({'sql':sql,'score':proposal['score']+12,
                    'reason':proposal['reason']+'+grounded-value+predicate-binding'})
    return result

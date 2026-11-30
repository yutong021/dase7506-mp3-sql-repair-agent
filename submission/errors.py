"""Targeted edits driven by actual SQLite error messages."""
import difflib
import re
from sqlglot import exp
from advanced import parse,tables_of,schema_map,column_names,rebuild_joins

def repairs(sql,error,schema):
    tree=parse(sql)
    if tree is None:return []
    message=error.get('message','');sm=schema_map(schema);result=[]
    match=re.search(r'(?:no such|ambiguous) column(?: name)?: ([\w.]+)',message)
    ambiguous=message.startswith('ambiguous column')
    if match and ambiguous:
        # Qualify every bare occurrence with the owner already used for the same name.
        name=match.group(1).split('.')[-1].lower()
        named=[col for col in tree.find_all(exp.Column) if col.name.lower()==name]
        owners=list(dict.fromkeys(col.table for col in named if col.table))
        if not owners:
            for select in tree.find_all(exp.Select):
                for t in tables_of(select):
                    if t.name.lower() in sm and name in column_names(sm[t.name.lower()]) and t.alias_or_name not in owners:
                        owners.append(t.alias_or_name)
        for owner in owners[:2]:
            c=tree.copy()
            for col in c.find_all(exp.Column):
                if col.name.lower()==name and not col.table:col.set('table',exp.to_identifier(owner))
            result.append(c.sql(dialect='sqlite'))
    if match:
        missing=match.group(1);parts=missing.split('.');name=parts[-1].lower();qualifier=parts[-2].lower() if len(parts)>1 else ''
        for i,col in enumerate(tree.find_all(exp.Column)):
            if col.name.lower()!=name or qualifier and col.table.lower()!=qualifier:continue
            if ambiguous and col.table:continue
            select=col.find_ancestor(exp.Select)
            if select is None:continue
            aliases={t.alias_or_name.lower():t.name.lower() for t in tables_of(select)}
            choices=[]
            for alias,physical in aliases.items():
                if physical not in sm:continue
                for candidate in sm[physical]['columns']:
                    target=candidate['name'];similarity=difflib.SequenceMatcher(None,re.sub('_','',name),re.sub('_','',target.lower())).ratio()
                    if similarity>=.5:
                        choices.append((similarity+(alias==qualifier)*.15,alias,target))
            for _,alias,target in sorted(choices,reverse=True)[:3]:
                c=tree.copy();changed=list(c.find_all(exp.Column))[i]
                changed.set('table',exp.to_identifier(alias));changed.set('this',exp.to_identifier(target))
                result.append(c.sql(dialect='sqlite'))
    match=re.search(r'no such table: ([\w]+)',message)
    if match:
        missing=match.group(1).lower()
        for target in difflib.get_close_matches(missing,list(sm),n=2,cutoff=.45):
            c=tree.copy()
            for t in c.find_all(exp.Table):
                if t.name.lower()==missing:
                    old_alias=t.alias_or_name;t.set('this',exp.to_identifier(sm[target]['name']))
                    if not t.alias:t.set('alias',exp.TableAlias(this=exp.to_identifier(old_alias)))
            fixed=rebuild_joins(c,schema)
            result.append((fixed or c).sql(dialect='sqlite'))
    if 'misuse of aggregate' in message.lower() and isinstance(tree,exp.Select) and tree.args.get('where'):
        c=tree.copy();condition=c.args['where'].this
        clauses=list(condition.flatten()) if isinstance(condition,exp.And) else [condition]
        aggregate=[e for e in clauses if any(isinstance(n,exp.AggFunc) for n in e.walk())]
        rest=[e for e in clauses if e not in aggregate]
        if aggregate:
            c.set('where',exp.Where(this=exp.and_(*rest)) if rest else None)
            c.set('having',exp.Having(this=exp.and_(*aggregate)))
            if not c.args.get('group'):
                c.set('group',exp.Group(expressions=[e.copy() for e in c.expressions if not any(isinstance(n,exp.AggFunc) for n in e.walk())]))
            result.append(c.sql(dialect='sqlite'))
    return result

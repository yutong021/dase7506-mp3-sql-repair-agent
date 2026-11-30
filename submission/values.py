"""Apply train-only categorical normalization to untrusted SQL proposals."""
from functools import lru_cache
import json
from pathlib import Path
from sqlglot import exp

@lru_cache(maxsize=1)
def profiles():
    return json.loads((Path(__file__).parent/'value-profiles.json').read_text())

def normalized(tree,schema=None):
    p=profiles();changed=tree.copy();modified=False
    aliases={(a['column'],a['source']):a['target'] for a in p['aliases']}
    bindings={(a['column'],a['source']):a for a in p.get('bindings',[])}
    from advanced import tables_of,schema_map,column_names
    sm=schema_map(schema or [])
    for node in changed.walk():
        pairs=[]
        if isinstance(node,(exp.EQ,exp.NEQ,exp.Like)) and isinstance(node.this,exp.Column):pairs=[(node.this,node.expression)]
        elif isinstance(node,exp.In) and isinstance(node.this,exp.Column):pairs=[(node.this,v) for v in node.expressions]
        for column,literal in pairs:
            if not isinstance(literal,exp.Literal) or not literal.is_string:continue
            original=literal.this;name=column.name.lower();value=aliases.get((name,original.lower()),original)
            binding=bindings.get((name,original.lower()))
            select=column.find_ancestor(exp.Select)
            active={t.alias_or_name.lower():t.name.lower() for t in tables_of(select)} if select is not None else {}
            physical=active.get(column.table.lower(),column.table.lower())
            if not physical and len(active)==1:physical=next(iter(active.values()))
            if binding and physical in sm and binding['target_column'] in column_names(sm[physical]):
                column.set('this',exp.to_identifier(binding['target_column']));value=binding['target'];modified=True
            profile=p['styles'].get(column.name.lower())
            if value==original and profile and any(c.isalpha() for c in value) and not (value.isupper() and len(value)<=3):
                style=profile['style']
                if style in ('lower','upper','title'):value=getattr(value,style)()
            if value!=original:literal.set('this',value);modified=True
    return changed if modified else None

"""Interpretable, non-LLM candidate features; no task or schema identities."""
import re
from functools import lru_cache
import json
from pathlib import Path
from collections import Counter
from advanced import parse, bare, words, tables_of, columns_of, column_names, key, schema_map, invalid_references
from sqlglot import exp

@lru_cache(maxsize=1)
def vocabulary():
    path=Path(__file__).parent/'vocabulary.json'
    return set(json.loads(path.read_text())['vocabulary']) if path.is_file() else set()


def features(proposal, observation, schema, hints):
    f = {"bias":1.0,"prior":proposal["score"]/30}
    tree = parse(proposal["sql"])
    if tree is None:
        return f
    q = observation["task"]["question"].lower()
    qw = words(q)
    tags = set(proposal["reason"].split("+"))
    for tag in tags: f["tag:"+tag]=1.0
    nodes = list(tree.walk())
    selects = list(tree.find_all(exp.Select))
    top = tree if isinstance(tree,exp.Select) else (selects[0] if selects else None)
    if top is None: return f
    tables = tables_of(top)
    f["tables"] = min(len(tables),6)/3
    f["nodes"] = min(len(nodes),150)/50
    f["selects"] = min(len(selects),5)/3
    f["invalid"] = float(invalid_references(top,schema))
    f["output_count_error"] = min(abs(len(top.expressions)-len(observation["example"]["columns"])),5)
    headers=[]
    import sqlglot
    for h in observation["example"]["columns"]:
        try:headers.append(bare(sqlglot.parse_one(h,read="sqlite")))
        except Exception:headers.append(h.lower())
    f["output_expression_match"] = sum(bare(e)==h for e,h in zip(top.expressions,headers))/max(1,len(headers))
    f["hint_votes"] = sum(key(s)==key(proposal["sql"]) for s in hints if isinstance(s,str))/4
    f["draft_same"] = float(key(observation["issue_sql"])==key(proposal["sql"]))
    f["empty_example"] = float(observation["example"]["row_count"]==0)
    f["example_truncated"] = float(observation["example"]["truncated"])
    f["ordered_task"] = float(observation["ordered"])
    properties = {
        "distinct":bool(top.args.get("distinct")),
        "group":bool(top.args.get("group")),
        "having":bool(top.args.get("having")),
        "order":bool(top.args.get("order")),
        "limit":bool(top.args.get("limit")),
        "count":any(isinstance(n,exp.Count) for n in nodes),
        "distinct_count":any(isinstance(n,exp.Count) and isinstance(n.this,exp.Distinct) for n in nodes),
        "sum":any(isinstance(n,exp.Sum) for n in nodes),
        "avg":any(isinstance(n,exp.Avg) for n in nodes),
        "minmax":any(isinstance(n,(exp.Min,exp.Max)) for n in nodes),
        "except":isinstance(tree,exp.Except),
        "intersect":isinstance(tree,exp.Intersect),
        "union":isinstance(tree,exp.Union),
        "join":bool(top.args.get("joins")),
        "left_join":any(j.args.get("side")=="LEFT" for j in top.args.get("joins",[])),
        "exists":any(isinstance(n,exp.Exists) for n in nodes),
        "null":any(isinstance(n,exp.Null) for n in nodes),
        "where":bool(top.args.get("where")),
    }
    for name,value in properties.items():f["sql:"+name]=float(value)
    intents = {
        "count":r"how many|number of|count|number that",
        "distinct":r"\bdistinct\b|\bdifferent\b|\bunique\b",
        "both":r"\bboth\b",
        "all":r"\ball\b|\bevery\b",
        "anti":r"\bnot\b|\bno\b|without|never|don't|doesn't",
        "each":r"\beach\b|\bper\b|for every|different.*each",
        "superlative":r"most|least|highest|lowest|largest|smallest|greatest|maximum|minimum|fewest|longest|shortest",
        "asc":r"ascending|least|lowest|smallest|fewest|alphabetical|earliest",
        "desc":r"descending|most|highest|largest|greatest|latest|longest",
        "average":r"average|\bmean\b",
        "total":r"\btotal\b|\bsum\b",
        "types":r"\btypes\b|\bkinds\b",
        "who":r"\bwho\b|\bwhose\b|\bwhich\b",
        "have":r"\bhave\b|\bhas\b|\bwith\b",
        "times":r"\btimes\b|\brecords\b",
    }
    for name,pattern in intents.items():
        if re.search(pattern,q):
            f["q:"+name]=1.0
            for prop,value in properties.items():
                if value:f["q:"+name+"*"+prop]=1.0
    tokens=[next(iter(words(t)),t) for t in re.findall(r'[a-z]+',q)]
    grams=set(tokens+[' '.join(tokens[i:i+2]) for i in range(len(tokens)-1)])&vocabulary()
    for gram in grams:
        f['gram:'+gram]=1.0
        for prop in ('distinct','group','join','count','distinct_count','sum','avg','except','intersect','left_join','order'):
            if properties[prop]:f['gram:'+gram+'*'+prop]=1.0
    overlap = [len(words(t.name)&qw - {"of","in","the","record"}) for t in tables]
    f["table_overlap"] = min(sum(overlap),6)/3
    f["unmentioned_tables"] = sum(not x for x in overlap)/3
    f["every_table_mentioned"] = float(bool(overlap) and all(overlap))
    subject=q
    for pattern in (r'\bfor (?:the |all |each )?([^?.;,]+)',
                    r'\b(?:names?|ids?|ages?|average|number) of (?:the |all )?([^?.;,]+)'):
        match=re.search(pattern,q)
        if match:
            subject=re.split(r'\b(?:who|whose|that|with|having|where|managed|ordered|sorted)\b',match.group(1))[0]
            break
    subject_words=words(' '.join(subject.split()[:9]))
    projected=[c for e in top.expressions for c in e.find_all(exp.Column)]
    subject_score=0;subject_known=0
    physical_by_alias={t.alias_or_name.lower():t.name for t in tables}
    for c in projected:
        physical=physical_by_alias.get(c.table.lower(),c.table)
        if physical:
            subject_known+=1;subject_score+=len(words(physical)&subject_words)
    f['projection_subject_overlap']=subject_score/max(1,subject_known)
    predicate_score=0;predicate_known=0
    for node in top.walk():
        if not isinstance(node,(exp.EQ,exp.NEQ,exp.GT,exp.GTE,exp.LT,exp.LTE)) or not isinstance(node.this,exp.Column) or not isinstance(node.expression,exp.Literal):continue
        value=node.expression.this.lower();position=q.find(value)
        if position<0:continue
        context=words(q[max(0,position-65):position])
        c=node.this;physical=physical_by_alias.get(c.table.lower(),c.table)
        predicate_score+=len((words(physical)|words(c.name))&context);predicate_known+=1
    f['predicate_context_overlap']=predicate_score/max(1,predicate_known)
    count_context=[]
    for match in re.finditer(r'(?:number of|number that|count of|most|least|fewest|more than|at least)\s+([^?.;,]+)',q):
        count_context.extend(match.group(1).split()[:6])
    target_words=words(' '.join(count_context))
    f['count_target_coverage']=sum(len(words(t.name)&target_words) for t in tables)/3
    projection_aliases={c.table.lower() for e in top.expressions for c in e.find_all(exp.Column)}
    f['count_child_target']=sum(len(words(t.name)&target_words) for t in tables if t.alias_or_name.lower() not in projection_aliases)/3
    f['count_parent_target']=sum(len(words(t.name)&target_words) for t in tables if t.alias_or_name.lower() in projection_aliases)/3
    f["ordered_missing"] = float(observation["ordered"] and not top.args.get("order"))
    sm = schema_map(schema)
    aliases={t.alias_or_name.lower():t.name.lower() for t in tables}
    refs={c.table.lower() for c in columns_of(top) if c.table}
    f["unused_tables"] = sum(t.alias_or_name.lower() not in refs for t in tables)/3
    f['reference_tables']=sum(t.name.lower().startswith('ref_') or t.name.lower().endswith('_type') for t in tables)/3
    # SQLite output types help distinguish an ID from a displayed entity name.
    output_types=[]
    for e in top.expressions:
        e=e.this if isinstance(e,exp.Alias) else e
        if isinstance(e,(exp.Count,exp.Sum,exp.Avg,exp.Add,exp.Sub,exp.Mul,exp.Div)):kind='number'
        else:
            c=next(e.find_all(exp.Column),None)
            physical=aliases.get(c.table.lower(),c.table.lower()) if c is not None else ''
            if not physical and c is not None:
                possible=[t for t in aliases.values() if t in sm and c.name.lower() in column_names(sm[t])]
                if len(possible)==1:physical=possible[0]
            dtype=next((x['type'].lower() for x in sm.get(physical,{}).get('columns',[]) if c is not None and x['name'].lower()==c.name.lower()),'')
            kind='number' if any(x in dtype for x in ('int','real','numeric','float','double','decimal')) else 'text' if any(x in dtype for x in ('text','char')) else 'unknown'
        output_types.append(kind)
    type_mismatch=0;type_known=0
    for index,kind in enumerate(output_types):
        observed=[r[index] for r in observation['example']['rows'] if index<len(r) and r[index] is not None]
        if observed and kind!='unknown':
            expected='number' if isinstance(observed[0],(int,float)) else 'text';type_known+=1;type_mismatch+=kind!=expected
    f['output_type_mismatch']=type_mismatch/max(1,type_known)
    literals=[];bad_literals=0
    for node in top.walk():
        if not isinstance(node,(exp.EQ,exp.NEQ,exp.GT,exp.GTE,exp.LT,exp.LTE)):continue
        if not isinstance(node.this,exp.Column) or not isinstance(node.expression,exp.Literal):continue
        c=node.this;literal=node.expression;literals.append(literal)
        physical=aliases.get(c.table.lower(),c.table.lower())
        dtype=next((x['type'].lower() for x in sm.get(physical,{}).get('columns',[]) if x['name'].lower()==c.name.lower()),'')
        if literal.is_string and not re.fullmatch(r'[-+\d.]+',literal.this) and any(x in dtype for x in ('int','real','numeric','decimal')):bad_literals+=1
    f['literal_type_mismatch']=bad_literals/max(1,len(literals))
    if literals:
        f['literal_lower']=sum(l.is_string and l.this.islower() for l in literals)/len(literals)
        f['literal_title']=sum(l.is_string and l.this.istitle() for l in literals)/len(literals)
        f['literal_upper']=sum(l.is_string and l.this.isupper() for l in literals)/len(literals)
    pk_group=0; nonpk_group=0
    group=top.args.get("group")
    if group:
        for c in group.find_all(exp.Column):
            meta=sm.get(aliases.get(c.table.lower(),c.table.lower()),{})
            is_pk=any(x["name"].lower()==c.name.lower() and x["pk"] for x in meta.get("columns",[]))
            pk_group+=is_pk;nonpk_group+=not is_pk
    f["pk_groups"]=pk_group/3;f["nonpk_groups"]=nonpk_group/3
    f["group_count"]=len(group.expressions)/3 if group else 0
    if properties["order"]:
        order=top.args["order"]
        f["order_desc"]=sum(bool(n.args.get("desc")) for n in order.expressions)/max(1,len(order.expressions))
        f["order_count"]=float(any(isinstance(n,exp.Count) for n in order.walk()))
        f["order_sum"]=float(any(isinstance(n,exp.Sum) for n in order.walk()))
    original=observation["history"][0]["observation"] if observation.get("history") else {}
    f["draft_matches"]=float(original.get("matches_example",False))
    for prop,value in properties.items():
        if value and f["empty_example"]:f["empty*"+prop]=1.0
    return f


@lru_cache(maxsize=12)
def component(name):
    data=json.loads((Path(__file__).parent/name).read_text())
    return data.get('weights',data)


def predict(weights, values):
    if weights.get('kind')=='small-mlp-non-llm':
        if '_feature_indices' not in weights:weights['_feature_indices']={name:i for i,name in enumerate(weights['features'])}
        hidden=weights['hidden_bias'].copy();indices=weights['_feature_indices']
        for name,value in values.items():
            index=indices.get(name)
            if index is None or not value:continue
            scaled=value/weights['scale'][index]
            for j,w in enumerate(weights['input_weights'][index]):hidden[j]+=scaled*w
        linear=sum(weights.get('linear_weights',{}).get(k,0)*v for k,v in values.items())
        return linear+weights['output_bias']+sum(max(0,h)*w for h,w in zip(hidden,weights['output_weights']))
    if weights.get('kind')=='ensemble-non-llm':
        return sum(c['weight']*predict(component(c['file']),values) for c in weights['components'])
    if weights.get('kind') in ('gradient-boosted-trees-non-llm','extra-trees-non-llm'):
        vector=[values.get(name,0) for name in weights['features']]
        score=weights['bias']
        for tree in weights['trees']:
            node=0
            while tree['left'][node]>=0:
                node=tree['left'][node] if vector[tree['feature'][node]]<=tree['threshold'][node] else tree['right'][node]
            score+=weights['learning_rate']*tree['value'][node]
        if weights['kind']=='extra-trees-non-llm':
            import math
            score=max(.00001,min(.99999,score))
            return math.log(score/(1-score))
        return score
    return sum(weights.get(name,0)*value for name,value in values.items())

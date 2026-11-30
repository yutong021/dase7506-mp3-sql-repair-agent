"""CPU SQL repair controller; all benchmark access goes through official tools.

No task IDs, reference answers, database paths, network clients, or model weights
are used. Hints are untrusted SQL proposals, checked before being selected.
"""
from collections import Counter
import difflib
import json
from pathlib import Path
import re

import sqlglot
from sqlglot import exp


def parse(sql):
    try:
        trees = sqlglot.parse(sql, read="sqlite")
        if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.SetOperation)):
            return None
        if any(isinstance(n, (exp.Insert, exp.Update, exp.Delete, exp.Create,
                              exp.Drop, exp.Command, exp.Into)) for n in trees[0].walk()):
            return None
        return trees[0]
    except (sqlglot.errors.SqlglotError, RecursionError, ValueError):
        return None


def canonical(sql):
    tree = parse(sql)
    return tree.sql(dialect="sqlite", normalize=True) if tree is not None else sql.strip()


def safe(sql):
    return isinstance(sql, str) and len(sql.encode("utf-8")) <= 16000 and parse(sql) is not None


def variants(sql, question, schema, error):
    """Small structural edits; never synthesize SQL from example result values."""
    tree = parse(sql)
    if tree is None:
        return []
    result = []

    def add(candidate):
        value = candidate.sql(dialect="sqlite")
        if safe(value):
            result.append(value)

    # Repair misspelled names only when actual execution identifies the name.
    message = (error or {}).get("message", "")
    match = re.search(r"no such (column|table): ([\w.]+)", message)
    if match and schema:
        kind, name = match.groups()
        available = ([t["name"] for t in schema] if kind == "table" else
                     [c["name"] for t in schema for c in t["columns"]])
        lookup = {v.lower(): v for v in available}
        choices = difflib.get_close_matches(name.split(".")[-1].lower(), lookup,
                                            n=2, cutoff=0.55)
        for choice in choices:
            changed = tree.copy()
            for node in changed.find_all(exp.Table if kind == "table" else exp.Column):
                if node.name.lower() == name.split(".")[-1].lower():
                    node.set("this", exp.to_identifier(lookup[choice]))
            add(changed)

    selects = list(tree.find_all(exp.Select))
    if selects:
        top = selects[0]
        # SQL joins often duplicate entities even if no DISTINCT was suggested.
        if not top.args.get("group") and not any(
                isinstance(x, exp.AggFunc) for item in top.expressions for x in item.walk()):
            changed = tree.copy()
            select = next(changed.find_all(exp.Select))
            select.set("distinct", None if select.args.get("distinct") else exp.Distinct())
            add(changed)

    for index, count in enumerate(tree.find_all(exp.Count)):
        if isinstance(count.this, exp.Star):
            continue
        changed = tree.copy()
        target = list(changed.find_all(exp.Count))[index]
        if isinstance(target.this, exp.Distinct):
            items = target.this.expressions
            if len(items) == 1:
                target.set("this", items[0].copy())
                add(changed)
        else:
            target.set("this", exp.Distinct(expressions=[target.this.copy()]))
            add(changed)

    question = question.lower()
    if any(word in question for word in ("most", "least", "highest", "lowest",
                                         "largest", "smallest", "descending", "ascending")):
        for index, _ in enumerate(tree.find_all(exp.Ordered)):
            changed = tree.copy()
            target = list(changed.find_all(exp.Ordered))[index]
            target.set("desc", not bool(target.args.get("desc")))
            add(changed)

    # Inclusive/exclusive comparisons are common repairable boundary mistakes.
    for source, target in ((exp.GT, exp.GTE), (exp.LT, exp.LTE),
                           (exp.GTE, exp.GT), (exp.LTE, exp.LT)):
        for index, node in enumerate(tree.find_all(source)):
            if not isinstance(node.expression, exp.Literal) or node.expression.is_string:
                continue
            changed = tree.copy()
            original = list(changed.find_all(source))[index]
            original.replace(target(this=original.this.copy(),
                                    expression=original.expression.copy()))
            add(changed)
    return result


class RepairAgent:
    def __init__(self, config):
        self.config = config

    def act(self, observation):
        history = observation["history"]
        draft = observation["issue_sql"]
        if not history:
            return {"tool": "check", "sql": draft}
        checks = [e for e in history if e["tool"] == "check"]
        passing = [e for e in checks if e["observation"].get("matches_example")]
        repaired_passing = [e for e in passing if canonical(e["sql"]) != canonical(draft)]
        if passing and (self.config.get("stop_on_original_match", False) or repaired_passing):
            return {"tool": "submit", "sql": (repaired_passing or passing)[0]["sql"]}

        hints = next((e["observation"] for e in history if e["tool"] == "repair_hint"), None)
        if hints is None and self.config.get("use_hints", True) and observation["remaining"]:
            return {"tool": "repair_hint"}
        checked = {canonical(e["sql"]) for e in checks}
        hints = [s for s in (hints or []) if safe(s)]
        counts = Counter(canonical(s) for s in hints)
        unique = {}
        for sql in hints:
            unique.setdefault(canonical(sql), sql)
        candidates = sorted(unique.values(), key=lambda s: -counts[canonical(s)])
        for sql in candidates:
            if canonical(sql) not in checked and observation["remaining"]:
                return {"tool": "check", "sql": sql}

        if passing:
            return {"tool": "submit", "sql": passing[0]["sql"]}

        if self.config.get("use_variants", True) and observation["remaining"]:
            schema = next((e["observation"] for e in history if e["tool"] == "schema"), None)
            if schema is None:
                return {"tool": "schema"}
            errors = {canonical(e["sql"]): e["observation"].get("error") for e in checks}
            generated = []
            for sql in candidates + [draft]:
                generated.extend(variants(sql, observation["task"]["question"], schema,
                                          errors.get(canonical(sql))))
            for sql in generated:
                if canonical(sql) not in checked:
                    return {"tool": "check", "sql": sql}

        # With no passing candidate, prefer a real executable result with the
        # correct output shape. This fallback never invents result constants.
        expected = observation["example"]
        def rank(event):
            feedback = event["observation"]
            return (bool(feedback.get("ok")),
                    len(feedback.get("columns", [])) == len(expected["columns"]),
                    -abs(feedback.get("row_count", 0) - expected["row_count"]),
                    counts.get(canonical(event["sql"]), 0))
        best = max(checks, key=rank)
        return {"tool": "submit", "sql": best["sql"]}


def create_agent(checkpoint=None):
    # Without an explicit checkpoint the shipped final configuration is used.
    path = Path(checkpoint) if checkpoint else Path(__file__).parent / "config.json"
    config = json.loads(path.read_text()) if path.is_file() else {}
    if config.get("live",False):
        from live import LiveAgent
        return LiveAgent(config)
    if config.get("advanced", False):
        from advanced import AdvancedAgent
        return AdvancedAgent(config)
    return RepairAgent(config)

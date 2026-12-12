from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal, getcontext
from functools import lru_cache
import ast
import difflib
import hashlib
import itertools
import json
import re

import yaml

# ---- dsl

getcontext().prec = 40

FUNCS = {"MIN", "MAX", "IS_NULL", "COALESCE", "IN", "NOT_IN", "ABS"}
_ALLOWED = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.Call,
    ast.Name, ast.Load, ast.Constant, ast.List, ast.Tuple,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)

class DSLError(ValueError):
    pass

def to_value(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, Decimal):
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(repr(v))
    if isinstance(v, str):
        s = v.strip()
        if s == "" or s.upper() in ("NULL", "NONE", "NAN"):
            return None
        try:
            return Decimal(s)
        except Exception:
            return v
    return v

@lru_cache(maxsize=4096)
def parse(expr: str) -> ast.Expression:
    try:
        tree = ast.parse(str(expr).strip(), mode="eval")
    except SyntaxError as e:
        raise DSLError(f"syntax error in {expr!r}: {e.msg}") from None
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise DSLError(f"not allowed in {expr!r}: {type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS:
                raise DSLError(f"unknown function in {expr!r}")
            if node.keywords:
                raise DSLError(f"keyword args not allowed in {expr!r}")
    return tree

def names(expr: str) -> set[str]:
    out = set()
    for node in ast.walk(parse(expr)):
        if isinstance(node, ast.Name) and node.id not in FUNCS and node.id != "NULL":
            out.add(node.id)
    return out

class _Eval:
    def __init__(self, env: dict, log: dict | None, tag: str):
        self.env, self.log, self.tag = env, log, tag

    def ev(self, n):
        m = getattr(self, "_" + type(n).__name__, None)
        if m is None:
            raise DSLError(f"cannot evaluate {type(n).__name__}")
        return m(n)

    def _Expression(self, n):
        return self.ev(n.body)

    def _Constant(self, n):
        if isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return Decimal(repr(n.value)) if isinstance(n.value, float) else Decimal(n.value)
        return n.value

    def _Name(self, n):
        if n.id == "NULL":
            return None
        if n.id not in self.env:
            raise DSLError(f"unknown variable {n.id!r}")
        return self.env[n.id]

    def _List(self, n):
        return [self.ev(e) for e in n.elts]

    _Tuple = _List

    def _UnaryOp(self, n):
        v = self.ev(n.operand)
        if isinstance(n.op, ast.Not):
            return not bool(v)
        if v is None:
            return None
        return -v if isinstance(n.op, ast.USub) else v

    def _BinOp(self, n):
        a, b = self.ev(n.left), self.ev(n.right)
        if a is None or b is None:
            return None
        if isinstance(n.op, ast.Add):
            return a + b
        if isinstance(n.op, ast.Sub):
            return a - b
        if isinstance(n.op, ast.Mult):
            return a * b
        if b == 0:
            raise DSLError("division by zero")
        return a / b

    def _BoolOp(self, n):
        if isinstance(n.op, ast.And):
            return all(bool(self.ev(v)) for v in n.values)
        return any(bool(self.ev(v)) for v in n.values)

    def _Compare(self, n):
        left = self.ev(n.left)
        for op, comp in zip(n.ops, n.comparators):
            right = self.ev(comp)
            if left is None or right is None:
                return False
            if isinstance(left, str) != isinstance(right, str):
                ok = isinstance(op, ast.NotEq)
            else:
                ok = {ast.Eq: left == right, ast.NotEq: left != right,
                      ast.Lt: left < right if not isinstance(left, str) else False,
                      ast.LtE: left <= right if not isinstance(left, str) else False,
                      ast.Gt: left > right if not isinstance(left, str) else False,
                      ast.GtE: left >= right if not isinstance(left, str) else False}[type(op)]
            if not ok:
                return False
            left = right
        return True

    def _Call(self, n):
        f = n.func.id
        if f in ("IN", "NOT_IN"):
            v, lst = self.ev(n.args[0]), self.ev(n.args[1])
            if v is None:
                return False
            return (v in lst) if f == "IN" else (v not in lst)
        args = [self.ev(a) for a in n.args]
        if f == "IS_NULL":
            return args[0] is None
        if f == "COALESCE":
            return next((a for a in args if a is not None), None)
        if f == "ABS":
            return None if args[0] is None else abs(args[0])
        vals = [(i, a) for i, a in enumerate(args) if a is not None]
        if not vals:
            res = None
            winners = []
        else:
            res = (min if f == "MIN" else max)(a for _, a in vals)
            winners = [i for i, a in vals if a == res]
        if self.log is not None:
            self.log[f"{self.tag}:{f}@{n.col_offset}"] = {
                "fn": f, "winners": winners, "values": [None if a is None else str(a) for a in args]}
        return res

def evaluate(expr: str, env: dict, log: dict | None = None, tag: str = ""):
    return _Eval(env, log, tag).ev(parse(expr))

def minmax_calls(expr: str):
    tree = parse(expr)
    out = []

    def walk(node, parent=None):
        if isinstance(node, ast.Call) and node.func.id in ("MIN", "MAX"):
            key = f"{node.func.id}@{node.col_offset}"
            out.append((key, node.func.id, len(node.args), parent[0] if parent else None,
                        parent[1] if parent else None))
            for i, a in enumerate(node.args):
                walk(a, (key, i))
            return
        for ch in ast.iter_child_nodes(node):
            walk(ch, parent)

    walk(tree.body)
    return out

def comparisons(expr: str):
    out = []
    for node in ast.walk(parse(expr)):
        if isinstance(node, ast.Compare):
            seq = [node.left] + list(node.comparators)
            for a, b in zip(seq, seq[1:]):
                for x, y in ((a, b), (b, a)):
                    if isinstance(x, ast.Name) and isinstance(y, ast.Constant) \
                            and isinstance(y.value, (int, float)) and not isinstance(y.value, bool):
                        out.append((x.id, Decimal(repr(y.value)) if isinstance(y.value, float) else Decimal(y.value)))
    return out

def conjuncts(expr: str) -> list[str]:
    tree = parse(expr)
    body = tree.body
    if isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And):
        return [ast.unparse(v) for v in body.values]
    return [ast.unparse(body)]

def string_literals(expr: str) -> set[str]:
    return {n.value for n in ast.walk(parse(expr)) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


# ---- oracle

def topo_order(specs: list[dict]) -> list[dict]:
    by_out = {s["output"]: s for s in specs}
    seen, order = set(), []

    def visit(s, stack=()):
        if s["rule_id"] in seen:
            return
        if s["rule_id"] in stack:
            raise ValueError(f"cycle at {s['rule_id']}")
        for inp in s["inputs"]:
            if inp in by_out:
                visit(by_out[inp], stack + (s["rule_id"],))
        seen.add(s["rule_id"])
        order.append(s)

    for s in specs:
        visit(s)
    return order

def leaf_inputs(specs: list[dict]) -> dict[str, dict]:
    outs = {s["output"] for s in specs}
    leaves = {}
    for s in specs:
        for name, meta in s["inputs"].items():
            if name not in outs:
                leaves.setdefault(name, dict(meta))
    return leaves

def _effective_inputs(spec, env, assumptions):
    eff = {}
    for name, meta in spec["inputs"].items():
        v = to_value(env.get(name))
        policy = meta.get("null", "KEEP")
        if v is None:
            if policy == "UNSPECIFIED":
                assumptions.append(f"{spec['rule_id']}: {name}=NULL behaviour not specified, assumed {meta.get('assume', 'KEEP')}")
                policy = meta.get("assume", "KEEP")
            if policy == "ZERO":
                v = Decimal(0)
        eff[name] = v
    return eff

def run_rule(spec: dict, env: dict) -> dict:
    assumptions: list[str] = []
    log: dict = {}
    rid = spec["rule_id"]
    eff = _effective_inputs(spec, env, assumptions)
    local = dict(eff)
    lets = {}
    for var, expr in spec.get("let", []):
        local[var] = lets[var] = evaluate(expr, local, log, rid)
    path, matched, result = None, None, None
    for i, o in enumerate(spec.get("overrides", [])):
        if evaluate(o["when"], local, None, rid):
            path, matched, result = "override", i, evaluate(o["then"], local, log, rid)
            break
    if path is None:
        if spec.get("table"):
            for i, row in enumerate(spec["table"]):
                if evaluate(row["when"], local, None, rid):
                    path, matched, result = "table", i, evaluate(row["then"], local, log, rid)
                    break
            if path is None:
                path = "default"
                d = spec.get("default")
                result = None if d is None else evaluate(d, local, log, rid)
                if d is None:
                    assumptions.append(f"{rid}: no table row matched and no default (gap)")
        else:
            path, result = "formula", evaluate(spec["result"], local, log, rid)
    raw = result
    post_fired = []
    for i, step in enumerate(spec.get("post", [])):
        if "round" in step:
            if result is not None:
                unit = Decimal(str(step["unit"]))
                rounded = (result / unit).to_integral_value(rounding=ROUND_FLOOR) * unit
                if rounded != result:
                    post_fired.append(i)
                result = rounded
        else:
            if evaluate(step["when"], {**local, "result": result}, None, rid):
                result = evaluate(step["then"], {**local, "result": result}, log, rid)
                post_fired.append(i)
    return {"rule_id": rid, "output": spec["output"], "inputs": eff, "lets": lets, "path": path,
            "matched": matched, "raw": raw, "post_fired": post_fired, "result": result,
            "minmax": log, "assumptions": assumptions}
def rows_matching(spec: dict, local: dict) -> dict:
    hit = {"override": [], "table": []}
    for kind in ("override", "table"):
        key = "overrides" if kind == "override" else "table"
        for i, r in enumerate(spec.get(key, [])):
            if evaluate(r["when"], local):
                hit[kind].append((i, evaluate(r["then"], local)))
    return hit


def atoms_with_context(expr: str):
    out = []

    def walk(node, ctx):
        if isinstance(node, ast.BoolOp):
            for i, v in enumerate(node.values):
                others = [ast.unparse(o) for j, o in enumerate(node.values) if j != i]
                extra = others if isinstance(node.op, ast.And) else [f"not ({o})" for o in others]
                walk(v, ctx + extra)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            walk(node.operand, ctx)
        else:
            out.append((ast.unparse(node), tuple(ctx)))

    walk(parse(expr).body, [])
    return out


# ---- flow

GATE_TYPES = ("ROUTING_GATE", "KO_GATE")


def tvar(trace: dict, ref: str):
    rid, var = ref.split(".", 1)
    t = trace.get(rid)
    if not t or t.get("path") == "skipped":
        return None
    if var in ("raw", "result"):
        return t[var]
    if var in t["lets"]:
        return t["lets"][var]
    return t["inputs"].get(var)


def _skipped(spec):
    return {"rule_id": spec["rule_id"], "output": spec["output"], "inputs": {}, "lets": {}, "path": "skipped",
            "matched": None, "raw": None, "post_fired": [], "result": None, "minmax": {}, "assumptions": []}


def rule_traces(trace):
    return [t for k, t in trace.items() if k != "__flow__"]


class Flow:
    def __init__(self, skeleton, specs):
        self.skeleton = skeleton
        by_id = {s["rule_id"]: s for s in specs}
        self.stages = []
        for st in skeleton["stages"]:
            members = []
            for r in st.get("rules", []):
                s = by_id.get(r["rule_id"])
                if s is None:
                    continue
                s["stage_id"], s["stage_type"] = st["stage_id"], st.get("type", "CALC")
                s["output_type"] = r.get("output_type", "INTERMEDIATE")
                s["reason_code"] = r.get("reason_code")
                s["name"] = r.get("name", "")
                members.append(s)
            self.stages.append((st, topo_order(members)))
        self.specs = [s for _, ms in self.stages for s in ms]
        self.by_id = {s["rule_id"]: s for s in self.specs}
        self.final_outputs = list(skeleton.get("final_outputs") or [])
        for st, _ in self.stages:
            for k in list((st.get("on_fail") or {})) + ([st["reason_field"]] if st.get("reason_field") else []):
                if k not in self.final_outputs:
                    self.final_outputs.append(k)
        self.leaves = leaf_inputs(self.specs)

    def run(self, features):
        env = {k: to_value(v) for k, v in features.items()}
        trace, stop = {}, None
        for st, members in self.stages:
            if stop:
                for s in members:
                    trace[s["rule_id"]] = _skipped(s)
                continue
            for s in members:
                try:
                    t = run_rule(s, env)
                except (DSLError, TypeError, ArithmeticError) as e:
                    t = dict(_skipped(s), path="error", assumptions=[f"{s['rule_id']}: lỗi khi chạy rule ({e})"])
                trace[s["rule_id"]] = t
                env[s["output"]] = t["result"]
            if st.get("type") in GATE_TYPES:
                failed = [s for s in members if trace[s["rule_id"]]["result"] is not True]
                if failed:
                    stop = {"stage_id": st["stage_id"], "type": st["type"], "failed": [s["rule_id"] for s in failed],
                            "reasons": [s.get("reason_code") or f"{s['rule_id']}:NO_CODE" for s in failed]}
                    for k, v in (st.get("on_fail") or {}).items():
                        env[k] = to_value(v)
                    if st.get("reason_field"):
                        env[st["reason_field"]] = "|".join(stop["reasons"])
        trace["__flow__"] = {"stopped": stop, "outputs": {k: env.get(k) for k in self.final_outputs}}
        return trace


def layer_of(spec):
    t = spec.get("stage_type")
    if t == "ROUTING_GATE":
        return "L0"
    if t == "KO_GATE":
        return "L1"
    return "L3" if spec.get("output_type") == "FINAL" else "L2"
# ---- analysis

def _dp(d: Decimal) -> int:
    return max(0, -d.normalize().as_tuple().exponent)

def epsilon_for(lits: list[Decimal]) -> Decimal:
    dp = max((_dp(l) for l in lits), default=0)
    return Decimal(1) if dp == 0 else Decimal(1).scaleb(-(dp + 1))

def ancestors(specs: list[dict]) -> dict[str, set[str]]:
    by_out = {s["output"]: s for s in specs}
    memo: dict[str, set[str]] = {}

    def leaves(s):
        if s["rule_id"] in memo:
            return memo[s["rule_id"]]
        acc = set()
        for i in s["inputs"]:
            acc |= leaves(by_out[i]) if i in by_out else {i}
        memo[s["rule_id"]] = acc
        return acc

    for s in specs:
        leaves(s)
    return memo

def _conditions(spec):
    for k in ("overrides", "table"):
        for i, r in enumerate(spec.get(k, [])):
            yield k, i, r["when"]
    for i, st in enumerate(spec.get("post", [])):
        if "when" in st:
            yield "post", i, st["when"]

def _thresholds(spec) -> dict[str, list[Decimal]]:
    out: dict[str, list[Decimal]] = {}
    for _, _, cond in _conditions(spec):
        for var, lit in comparisons(cond):
            out.setdefault(var, []).append(lit)
    return out

def _local(trace_rule: dict) -> dict:
    return {**trace_rule["inputs"], **trace_rule["lets"]}

def static_issues(specs: list[dict], feature_names: dict[str, str] | None = None) -> list[dict]:
    issues = []

    def add(sev, kind, rule, text, question=""):
        issues.append({"id": f"ISS{len(issues)+1:03d}", "severity": sev, "type": kind, "rule_id": rule,
                       "text": text, "question": question})

    if feature_names is not None:
        lower = {n.lower(): n for n in feature_names}
        for leaf, meta in leaf_inputs(specs).items():
            if leaf.lower() not in lower:
                users = [s["rule_id"] for s in specs if leaf in s["inputs"]]
                cands = difflib.get_close_matches(leaf.lower(), list(lower), n=5, cutoff=0.5)
                add("BLOCKER", "EXTERNAL_INPUT", ",".join(users),
                    f"Input '{leaf}' is not an XML feature and no rule in this flow produces it.",
                    f"Which flow produces '{leaf}' (income, DSC, PD...)? Add that rule file to rule_sources, or map it to a feature in external_inputs. "
                    f"Name-based candidates: {', '.join(lower[c] for c in cands) or 'none'}")

    for spec in specs:
        rid = spec["rule_id"]
        for name, meta in spec["inputs"].items():
            if meta.get("null") == "UNSPECIFIED":
                add("MAJOR", "NULL_UNSPECIFIED", rid,
                    f"Behaviour when '{name}' is NULL is not specified (oracle assumes {meta.get('assume', 'KEEP')}).",
                    f"If {name} is NULL, is it treated as 0, or is the result NULL / an error?")
        if spec.get("table") or spec.get("overrides"):
            ths = _thresholds(spec)
            axes = {}
            for var, lits in ths.items():
                if var == "result":
                    continue
                eps = epsilon_for(lits)
                pts = sorted({p for l in lits for p in (l - eps, l, l + eps)})
                if spec["inputs"].get(var, {}).get("null") in ("KEEP", "UNSPECIFIED"):
                    pts.append(None)
                axes[var] = pts
            for name, meta in spec["inputs"].items():
                if meta.get("kind") == "category":
                    axes[name] = list(meta.get("values", [])) + ["__OTHER__", None]
            keys = list(axes)
            seen, conflict_issue = set(), {}
            for combo in itertools.product(*[axes[k] for k in keys]):
                local = {n: (None if meta.get("null") == "KEEP" else Decimal(0)) for n, meta in spec["inputs"].items()}
                for var, _ in spec.get("let", []):
                    local[var] = Decimal(0)
                local.update(dict(zip(keys, combo)))
                try:
                    hit = rows_matching(spec, local)
                except DSLError:
                    continue
                pt = ", ".join(f"{k}={'NULL' if v is None else v}" for k, v in zip(keys, combo))
                tvals = {str(v) for _, v in hit["table"]}
                if len(tvals) > 1:
                    sig = ("OVERLAP", tuple(i for i, _ in hit["table"]))
                    if sig not in seen:
                        seen.add(sig)
                        add("BLOCKER", "OVERLAP", rid, f"Nhiều dòng bảng cùng khớp tại [{pt}] nhưng cho kết quả khác nhau: "
                            + "; ".join(f"dòng {i+1} -> {v}" for i, v in hit["table"]),
                            "Dòng nào được áp dụng?")
                if hit["override"] and hit["table"]:
                    ov = hit["override"][0][1]
                    ov_vars = names(spec["overrides"][hit["override"][0][0]]["when"])
                    clash = [(i, v) for i, v in hit["table"] if v != ov and names(spec["table"][i]["when"]) & ov_vars]
                    if clash:
                        sig = ("CONFLICT", hit["override"][0][0])
                        if sig in seen:
                            conflict_issue[sig]["text"] += f"; [{pt}] dòng " + ", ".join(
                                f"{i+1} -> {v}" for i, v in clash)
                        else:
                            seen.add(sig)
                            src = spec["overrides"][hit["override"][0][0]].get("src", "special rule")
                            add("BLOCKER", "CONFLICT", rid,
                                f"Tại [{pt}] special rule ({src}) trả {ov} nhưng dòng bảng "
                                + ", ".join(f"{i+1}" for i, _ in clash) + " trả "
                                + ", ".join(str(v) for _, v in clash),
                                "Bên nào thắng? Hiện special rule làm các dòng bảng đó không bao giờ được dùng.")
                            conflict_issue[sig] = issues[-1]
                if spec.get("table") and not hit["table"] and not hit["override"] and spec.get("default") is None:
                    sig = ("GAP", rid)
                    if sig in seen:
                        gap = conflict_issue[sig]
                        gap["n"] = gap.get("n", 1) + 1
                        if gap["n"] <= 4:
                            gap["text"] = gap["text"].replace(" và không có", f"; [{pt}] và không có", 1)
                    else:
                        seen.add(sig)
                        add("MAJOR", "GAP", rid, f"Không dòng nào khớp tại [{pt}] và không có giá trị mặc định.",
                            "Trường hợp này trả gì?")
                        conflict_issue[sig] = issues[-1]
            gap = conflict_issue.get(("GAP", rid))
            if gap and gap.get("n", 1) > 4:
                gap["text"] += f" (tổng {gap['n']} điểm, xem kịch bản NULL/âm của rule này)"
        for n in spec.get("notes", []):
            add(n.get("severity", "MINOR"), n.get("type", "NOTE"), rid, n["text"], n.get("question", ""))
    return issues

def _call_args(expr: str) -> dict:
    import ast
    tree = parse(expr)
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.func.id in ("MIN", "MAX"):
            out[f"{node.func.id}@{node.col_offset}"] = [ast.unparse(a) for a in node.args]
    return out


# ---- goals

def _conds_with_prefix(spec):
    out, prev = [], []
    for i, o in enumerate(spec.get("overrides", [])):
        out.append((f"special rule {i+1}", o["when"], tuple(prev)))
        prev.append(f"not ({o['when']})")
    for i, r in enumerate(spec.get("table", [])):
        out.append((f"row {i+1}", r["when"], tuple(prev)))
        prev.append(f"not ({r['when']})")
    for i, st in enumerate(spec.get("post", [])):
        if "when" in st:
            out.append((f"post {i+1}", st["when"], ()))
    if spec.get("stage_type") in GATE_TYPES and spec.get("result"):
        out.append(("gate condition", spec["result"], ()))
    return out


def _ran(tr, rid):
    return tr.get(rid, {}).get("path") not in (None, "skipped")


def _stage_ran(tr, ids):
    return all(_ran(tr, i) for i in ids)


def _env_of(t):
    return {**t["inputs"], **t["lets"], "result": t["raw"]}


def _true(expr, env):
    try:
        return bool(evaluate(expr, env))
    except DSLError:
        return False


def category_values(flow):
    vals = {}
    for s in flow.specs:
        for n, m in s["inputs"].items():
            if m.get("kind") == "category":
                vals.setdefault(n, set()).update(m.get("values") or [])
        exprs = [e for _, e, _ in _conds_with_prefix(s)]
        for e in exprs:
            for node in ast.walk(parse(e)):
                if isinstance(node, ast.Compare):
                    seq = [node.left] + list(node.comparators)
                    for a, b in zip(seq, seq[1:]):
                        for x, y in ((a, b), (b, a)):
                            if isinstance(x, ast.Name) and isinstance(y, ast.Constant) and isinstance(y.value, str):
                                vals.setdefault(x.id, set()).add(y.value)
                if isinstance(node, ast.Call) and node.func.id in ("IN", "NOT_IN") and isinstance(node.args[0], ast.Name):
                    lst = node.args[1]
                    if isinstance(lst, (ast.List, ast.Tuple)):
                        vals.setdefault(node.args[0].id, set()).update(
                            c.value for c in lst.elts if isinstance(c, ast.Constant) and isinstance(c.value, str))
    return {k: sorted(v) for k, v in vals.items()}


def make_goals(flow):
    specs = flow.specs
    goals, seen = [], set()
    anc = ancestors(specs)
    outs = {s["output"] for s in specs}
    catv = category_values(flow)

    def add(spec, kind, desc, check, target=None, leaves=None, key=None, assign=None, members=None):
        k = (spec["rule_id"], kind, key or desc)
        if k in seen:
            return
        seen.add(k)
        goals.append({"id": f"G{len(goals)+1:04d}", "rule_id": spec["rule_id"], "layer": layer_of(spec),
                      "kind": kind, "desc": desc, "check": check, "target": target,
                      "leaves": sorted(leaves if leaves is not None else anc[spec["rule_id"]]),
                      "assign": assign, "members": members})

    for spec in specs:
        rid = spec["rule_id"]
        short = f"{rid} ({spec['output']})"

        for i, o in enumerate(spec.get("overrides", [])):
            add(spec, "BRANCH", f"{short}: special rule {i+1} [{o['when']}] -> {o['then']}",
                lambda tr, f, rid=rid, i=i: tr[rid]["path"] == "override" and tr[rid]["matched"] == i)
        for i, r in enumerate(spec.get("table", [])):
            add(spec, "BRANCH", f"{short}: row {i+1} [{r['when']}] -> {r['then']}",
                lambda tr, f, rid=rid, i=i: tr[rid]["path"] == "table" and tr[rid]["matched"] == i)
        if spec.get("table") and spec.get("default") is not None:
            add(spec, "BRANCH", f"{short}: no row matches -> default {spec['default']}",
                lambda tr, f, rid=rid: tr[rid]["path"] == "default")

        lits = {}
        for _, cond, _ in _conds_with_prefix(spec):
            for var, lit in comparisons(cond):
                lits.setdefault(var, []).append(lit)
        eps = {v: epsilon_for(l) for v, l in lits.items()}
        for where, cond, prefix in _conds_with_prefix(spec):
            for atom, ctx in atoms_with_context(cond):
                own = names(atom)
                ctx_all = tuple(c for c in tuple(ctx) + tuple(prefix) if not (names(c) & own))
                ctx_txt = f" | khi {' and '.join(ctx_all)}" if ctx_all else ""
                num = comparisons(atom)
                if num:
                    for var, lit in num:
                        ref = f"{rid}.raw" if var == "result" else f"{rid}.{var}"
                        for val in (lit - eps[var], lit, lit + eps[var]):
                            add(spec, "BOUNDARY", f"{short} {where}: {var} = {val}{ctx_txt}",
                                lambda tr, f, rid=rid, ref=ref, val=val, ctx=ctx_all:
                                    _ran(tr, rid) and tvar(tr, ref) == val and all(_true(c, _env_of(tr[rid])) for c in ctx),
                                target=(ref, val), key=(var, str(val), ctx_all))
                else:
                    for want in (True, False):
                        add(spec, "CONDITION", f"{short} {where}: [{atom}] = {want}{ctx_txt}",
                            lambda tr, f, rid=rid, atom=atom, want=want, ctx=ctx_all:
                                _ran(tr, rid) and _true(atom, _env_of(tr[rid])) == want
                                and all(_true(c, _env_of(tr[rid])) for c in ctx),
                            key=(atom, want, ctx_all))

        for i, st in enumerate(spec.get("post", [])):
            if "round" in st:
                u = Decimal(str(st["unit"]))
                add(spec, "ROUND", f"{short}: value has a remainder below {u} -> rounded down",
                    lambda tr, f, rid=rid, i=i, u=u: _ran(tr, rid) and i in tr[rid]["post_fired"] and (tr[rid]["raw"] or 0) >= u)
                add(spec, "ROUND", f"{short}: value is an exact multiple of {u}",
                    lambda tr, f, rid=rid, u=u: _ran(tr, rid) and isinstance(tr[rid]["raw"], Decimal)
                        and tr[rid]["raw"] > 0 and tr[rid]["raw"] % u == 0)
            else:
                add(spec, "POST", f"{short}: post rule fires [{st['when']}] -> {st['then']}",
                    lambda tr, f, rid=rid, i=i: _ran(tr, rid) and i in tr[rid]["post_fired"])

        exprs = [spec["result"]] if spec.get("result") else []
        exprs += [r["then"] for r in spec.get("table", [])]
        for e in exprs:
            calls = minmax_calls(e)
            args = _call_args(e)
            for key, fn, n, parent, pidx in calls:
                for k in range(n):
                    def chk(tr, f, rid=rid, key=key, k=k, parent=parent, pidx=pidx):
                        if not _ran(tr, rid):
                            return False
                        mm = tr[rid]["minmax"]
                        me = mm.get(f"{rid}:{key}")
                        if not me or me["winners"] != [k]:
                            return False
                        if parent:
                            pm = mm.get(f"{rid}:{parent}")
                            return bool(pm) and pm["winners"] == [pidx]
                        return True
                    nested = f" (và {parent.split('@')[0]} chọn nhánh này)" if parent else ""
                    add(spec, "BINDING", f"{short}: {fn} chọn '{args[key][k]}'{nested}", chk, key=(e, key, k))

        leaf_ins = [n for n, m in spec["inputs"].items() if n not in outs]
        for n in leaf_ins:
            if spec["inputs"][n].get("kind") != "category":
                add(spec, "NULL", f"{short}: {n} is NULL",
                    lambda tr, f, n=n, rid=rid: _ran(tr, rid) and to_value(f.get(n)) is None, leaves=[n] + sorted(anc[rid]))
        zl = [n for n in leaf_ins if spec["inputs"][n].get("null") in ("ZERO", "UNSPECIFIED")]
        if len(zl) >= 2:
            add(spec, "NULL", f"{short}: all of {', '.join(zl)} are NULL",
                lambda tr, f, zl=tuple(zl), rid=rid: _ran(tr, rid) and all(to_value(f.get(n)) is None for n in zl),
                assign={n: None for n in zl})
        for n in leaf_ins:
            if spec["inputs"][n].get("kind", "amount") in ("amount", "ratio"):
                add(spec, "NEGATIVE", f"{short}: {n} < 0",
                    lambda tr, f, n=n, rid=rid: _ran(tr, rid) and isinstance(to_value(f.get(n)), Decimal) and to_value(f.get(n)) < 0,
                    leaves=[n] + sorted(anc[rid]))
        for n in (spec.get("test_hints") or {}).get("ignored_inputs", []):
            add(spec, "IGNORED", f"{short}: {n} large but must not change the result",
                lambda tr, f, n=n, rid=rid: _ran(tr, rid) and isinstance(to_value(f.get(n)), Decimal) and to_value(f.get(n)) >= 10**9)

        for n in leaf_ins:
            if n not in catv:
                continue
            vals = catv[n]
            probes = list(vals) + ["__OTHER__", None] + [v.lower() for v in vals if v.lower() != v][:1]
            for v in probes:
                label = "NULL" if v is None else ("giá trị khác" if v == "__OTHER__" else repr(v))
                add(spec, "CATEGORY", f"{short}: {n} = {label}",
                    lambda tr, f, n=n, v=v, vals=tuple(vals), rid=rid: _ran(tr, rid) and (
                        to_value(f.get(n)) is None if v is None else
                        (isinstance(f.get(n), str) and f.get(n) not in vals and f.get(n).upper() not in {x.upper() for x in vals})
                        if v == "__OTHER__" else f.get(n) == v),
                    leaves=[n] + sorted(anc[rid]), key=(n, v))

    for st, members in flow.stages:
        if st.get("type") not in GATE_TYPES or not members:
            continue
        ids = [s["rule_id"] for s in members]
        first = members[0]
        add(first, "GATE", f"{st['stage_id']} {st.get('name','')}: đạt tất cả điều kiện",
            lambda tr, f, ids=tuple(ids): _stage_ran(tr, ids) and all(tr[i]["result"] is True for i in ids),
            leaves=sorted(set().union(*[anc[i] for i in ids])))
        for s in members:
            add(s, "GATE", f"{st['stage_id']}: chỉ trượt {s['rule_id']} ({s.get('reason_code') or 'chưa có mã'})",
                lambda tr, f, me=s["rule_id"], ids=tuple(ids): _stage_ran(tr, ids) and tr[me]["result"] is not True
                    and all(tr[i]["result"] is True for i in ids if i != me), key=("only", s["rule_id"]),
                members=("only", s["rule_id"]))
        for a, b in itertools.combinations(members, 2):
            add(a, "GATE", f"{st['stage_id']}: trượt cùng lúc {a['rule_id']} + {b['rule_id']}",
                lambda tr, f, x=a["rule_id"], y=b["rule_id"]: tr.get(x, {}).get("result") is False
                    and tr.get(y, {}).get("result") is False,
                leaves=sorted(anc[a["rule_id"]] | anc[b["rule_id"]]), members=("combo", a["rule_id"], b["rule_id"]))
        if len(members) > 2:
            add(first, "GATE", f"{st['stage_id']}: trượt tất cả điều kiện",
                lambda tr, f, ids=tuple(ids): _stage_ran(tr, ids) and all(tr[i]["result"] is False for i in ids),
                leaves=sorted(set().union(*[anc[i] for i in ids])), members=("combo",) + tuple(ids))
    return goals
# ---- search

D = Decimal
LADDER = {
    "amount": [D(x) for x in ("-1000000000", "-1000", "-1", "0", "1", "2", "3", "5", "10", "1000000", "10000000",
                               "50000000", "100000000", "300000000", "500000000", "1000000000", "2000000000",
                               "5000000000", "10000000000", "20000000000", "50000000000", "100000000000",
                               "200000000000")],
    "ratio": [D(x) for x in ("-0.1", "-0.001", "0", "0.00001", "0.0001", "0.001", "0.0028", "0.005", "0.0135",
                              "0.03", "0.0427", "0.05", "0.1", "0.5", "1")],
}
LADDER["count"] = LADDER["amount"]
QUANT = {"amount": D("0.01"), "count": D("1"), "ratio": D("0.00000001")}


def _q(x: D, kind: str) -> D:
    if x == x.to_integral_value():
        return x.quantize(D(1))
    return x.quantize(QUANT.get(kind, QUANT["amount"]))


class Searcher:
    def __init__(self, flow, seeds, budget=5000):
        self.flow = flow
        self.leaves = flow.leaves
        self.catv = category_values(flow)
        self.seeds = seeds
        self.budget = budget
        self.evals = 0
        self.cache = {}
        self.near = {}
        for spec in flow.specs:
            for _, cond, _ in _conds_with_prefix(spec):
                for var, lit in comparisons(cond):
                    if var in self.leaves:
                        e = epsilon_for([lit])
                        self.near.setdefault(var, set()).update({lit - e, lit, lit + e})

    def kind(self, leaf):
        if leaf in self.catv:
            return "category"
        return self.leaves.get(leaf, {}).get("kind", "amount")

    def domain(self, leaf):
        if self.kind(leaf) == "category":
            vals = self.catv.get(leaf) or list(self.leaves.get(leaf, {}).get("values") or [])
            return list(vals) + ["OTHER_VALUE", None] + [v.lower() for v in vals if v.lower() != v][:1]
        ladder = LADDER.get(self.kind(leaf), LADDER["amount"])
        near = sorted(self.near.get(leaf, ()), key=lambda x: (x < 0, abs(x)))
        pos = [x for x in ladder if x > 0 and x not in near]
        neg = [x for x in ladder if x < 0 and x not in near]
        return near + pos + [D(0), None] + neg

    def run(self, feats):
        key = tuple(sorted((k, str(v)) for k, v in feats.items()))
        tr = self.cache.get(key)
        if tr is None:
            self.evals += 1
            tr = self.flow.run(feats)
            if len(self.cache) < 200000:
                self.cache[key] = tr
        return tr

    def ok(self, goal, feats):
        try:
            tr = self.run(feats)
            return bool(goal["check"](tr, feats)), tr
        except Exception:
            return False, None

    def clean(self, feats):
        tr = self.run(feats)
        return not any(t["assumptions"] for t in rule_traces(tr))

    def solve(self, goal, base, leaf):
        ref, val = goal["target"]
        kind = self.kind(leaf)
        if kind == "category":
            return None

        def f(x):
            feats = dict(base)
            feats[leaf] = x
            try:
                v = tvar(self.run(feats), ref)
            except Exception:
                return None
            return v - val if isinstance(v, Decimal) else None

        ladder = LADDER.get(kind, LADDER["amount"])
        pts = sorted(set(ladder + [val, -val, val * 10, val * 20, val / D("0.05"), val / D("0.0676")]))
        vals = [(x, f(x)) for x in pts]
        vals = [(x, y) for x, y in vals if y is not None]
        for x, y in vals:
            if y == 0:
                feats = dict(base); feats[leaf] = x
                if self.ok(goal, feats)[0]:
                    return feats
        for (a, fa), (b, fb) in zip(vals, vals[1:]):
            if (fa < 0) == (fb < 0):
                continue
            for _ in range(80):
                if fb == fa:
                    break
                x = _q(a + (-fa) * (b - a) / (fb - fa), kind)
                if not (min(a, b) <= x <= max(a, b)) or x in (a, b):
                    x = _q((a + b) / 2, kind)
                    if x in (a, b):
                        break
                fx = f(x)
                if fx is None:
                    break
                if fx == 0:
                    feats = dict(base); feats[leaf] = x
                    if self.ok(goal, feats)[0]:
                        return feats
                    break
                if (fx < 0) == (fa < 0):
                    a, fa = x, fx
                else:
                    b, fb = x, fx
        return None

    def find(self, goal):
        seeds = sorted(self.seeds, key=lambda s: not self.clean(s["values"]))
        cands = [l for l in goal["leaves"] if l in self.leaves] or list(self.leaves)
        start = self.evals
        for s in seeds:
            if self.ok(goal, s["values"])[0]:
                return s, dict(s["values"]), "seed"
        if goal.get("assign"):
            for s in seeds:
                feats = dict(s["values"], **goal["assign"])
                if self.ok(goal, feats)[0]:
                    return s, feats, "đặt " + ", ".join(f"{k}={v}" for k, v in goal["assign"].items())
        if goal.get("target"):
            for s in seeds:
                for leaf in cands:
                    r = self.solve(goal, s["values"], leaf)
                    if r is not None:
                        return s, r, f"giải {leaf}={r[leaf]}"
        for s in seeds:
            for leaf in cands:
                for v in self.domain(leaf):
                    feats = dict(s["values"]); feats[leaf] = v
                    if self.ok(goal, feats)[0]:
                        return s, feats, f"đặt {leaf}={v}"
        for s in seeds:
            for l1 in cands:
                for v1 in self.domain(l1):
                    base = dict(s["values"]); base[l1] = v1
                    for l2 in cands:
                        if l2 == l1:
                            continue
                        if self.evals - start > self.budget:
                            return None
                        if goal.get("target"):
                            r = self.solve(goal, base, l2)
                            if r is not None:
                                return s, r, f"đặt {l1}={v1}, giải {l2}={r[l2]}"
                        else:
                            for v2 in self.domain(l2):
                                feats = dict(base); feats[l2] = v2
                                if self.ok(goal, feats)[0]:
                                    return s, feats, f"đặt {l1}={v1}, {l2}={v2}"
        return None
# ---- designer

def fmt(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, Decimal):
        v = v.normalize()
        return format(v, "f")
    return v


def _key(feats: dict) -> str:
    return json.dumps({k: fmt(to_value(v)) for k, v in sorted(feats.items())}, ensure_ascii=False)


def conflicts_at(flow, trace) -> list[str]:
    out = []
    for spec in flow.specs:
        t = trace.get(spec["rule_id"])
        if not t or t["path"] == "skipped" or not (spec.get("table") or spec.get("overrides")):
            continue
        try:
            hit = rows_matching(spec, {**t["inputs"], **t["lets"]})
        except DSLError:
            continue
        ov_vars = names(spec["overrides"][hit["override"][0][0]]["when"]) if hit["override"] else set()
        if hit["override"] and any(v != hit["override"][0][1] and names(spec["table"][i]["when"]) & ov_vars
                                   for i, v in hit["table"]):
            out.append(f"{spec['rule_id']}: special rule và bảng cho kết quả khác nhau tại điểm này")
        if len({str(v) for _, v in hit["table"]}) > 1:
            out.append(f"{spec['rule_id']}: nhiều dòng bảng cùng khớp tại điểm này")
    return out


def _safe(g, tr, f):
    try:
        return bool(g["check"](tr, f))
    except Exception:
        return False


def design(flow, seeds, missing_inputs=(), budget=5000, log=print):
    goals = make_goals(flow)
    s = Searcher(flow, seeds, budget=budget)
    found = {}
    for g in goals:
        found[g["id"]] = s.find(g)
    single = {g["members"][1]: found[g["id"]] for g in goals
              if g.get("members") and g["members"][0] == "only" and found[g["id"]]}
    for g in goals:
        m = g.get("members")
        if found[g["id"]] or not m or m[0] != "combo" or not all(i in single for i in m[1:]):
            continue
        seed = single[m[1]][0]
        feats = dict(seed["values"])
        for i in m[1:]:
            feats.update({k: v for k, v in single[i][1].items() if seed["values"].get(k) != v})
        if s.ok(g, feats)[0]:
            found[g["id"]] = (seed, feats, "ghép các hồ sơ trượt từng điều kiện")
    log(f"{len(goals)} mục tiêu, {sum(v is not None for v in found.values())} tìm được hồ sơ, {s.evals} lần chạy oracle")

    cases, by_key = [], {}
    for g in goals:
        r = found[g["id"]]
        if r is None:
            continue
        seed, feats, how = r
        k = _key(feats)
        if k in by_key:
            continue
        c = {"primary_goal": g["id"], "layer": g["layer"], "kind": g["kind"], "rule_id": g["rule_id"],
             "title": g["desc"], "seed": seed["name"], "how_built": how, "features": feats}
        by_key[k] = c
        cases.append(c)
    for sd in seeds:
        k = _key(sd["values"])
        if k not in by_key:
            c = {"primary_goal": "", "layer": "L4", "kind": "PERSONA", "rule_id": "", "title": sd["name"],
                 "seed": sd["name"], "how_built": "persona", "features": dict(sd["values"])}
            by_key[k] = c
            cases.append(c)
    order = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}
    cases.sort(key=lambda c: (order.get(c["layer"], 9), c["primary_goal"]))

    leaves = flow.leaves
    missing = sorted(set(missing_inputs) & set(leaves))
    case_rows, input_rows, expected_rows = [], [], []
    for i, c in enumerate(cases, 1):
        tc_id = f"TC{i:04d}"
        tr = s.run(c["features"])
        c["covers"] = [g["id"] for g in goals if _safe(g, tr, c["features"])]
        flags = sorted({a for t in rule_traces(tr) for a in t["assumptions"]}) + conflicts_at(flow, tr)
        stop = tr["__flow__"]["stopped"]
        case_rows.append({
            "tc_id": tc_id, "layer": c["layer"], "kind": c["kind"], "rule_id": c["rule_id"], "title": c["title"],
            "seed": c["seed"], "how_built": c["how_built"], "goals_covered": len(c["covers"]),
            "flow_result": "PASS" if not stop else f"STOP@{stop['stage_id']}",
            "reasons": "|".join(stop["reasons"]) if stop else "",
            "final_outputs": json.dumps({k: fmt(v) for k, v in tr["__flow__"]["outputs"].items()}, ensure_ascii=False),
            "status": "CẦN LÀM RÕ" if flags else "OK", "flags": " | ".join(flags),
            "missing_inputs_used": ",".join(missing)})
        for name in leaves:
            v = to_value(c["features"].get(name))
            input_rows.append({"tc_id": tc_id, "feature": name, "value": fmt(v), "is_null": v is None,
                               "missing_input": name in missing})
        for spec in flow.specs:
            t = tr[spec["rule_id"]]
            expected_rows.append({"tc_id": tc_id, "stage_id": spec["stage_id"], "rule_id": spec["rule_id"],
                                  "output_field": spec["output"], "output_type": spec.get("output_type"),
                                  "expected_value": fmt(t["result"]), "path": t["path"],
                                  "matched_row": None if t["matched"] is None else t["matched"] + 1})
        for k, v in tr["__flow__"]["outputs"].items():
            expected_rows.append({"tc_id": tc_id, "stage_id": "FLOW", "rule_id": "__flow__", "output_field": k,
                                  "output_type": "FLOW_OUTPUT", "expected_value": fmt(v), "path": "", "matched_row": None})
        c["tc_id"] = tc_id

    goal_rows = []
    for g in goals:
        by = [c["tc_id"] for c in cases if g["id"] in c["covers"]]
        goal_rows.append({"goal_id": g["id"], "layer": g["layer"], "rule_id": g["rule_id"], "kind": g["kind"],
                          "description": g["desc"], "status": "COVERED" if by else "NOT_REACHED",
                          "tc_ids": ",".join(by[:50]), "n_cases": len(by)})
    return {"cases": case_rows, "inputs": input_rows, "expected": expected_rows, "goals": goal_rows,
            "oracle_runs": s.evals}
# ---- io

def _hash(text: str) -> str:
    norm = "\n".join(l.rstrip() for l in text.strip().splitlines())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

def load_feature_dictionary(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or cells[0] in ("name", "") or set(cells[0]) <= {"-"}:
            continue
        out.append({"name": cells[0], "category": cells[1], "format": cells[2].lower()})
    return out


# ---- manifest / delta

def read_text(path):
    return open(path, encoding="utf-8").read()


def load_manifest(path):
    return yaml.safe_load(read_text(path))


def table(manifest, name):
    return f"{manifest['output']['catalog']}.{manifest['output']['schema']}.{name}"



def write_rows(spark, rows: list[dict], table: str, mode: str = "append", extra: dict | None = None):
    from pyspark.sql.types import StructField, StructType, StringType

    rows = [dict(r, **(extra or {})) for r in rows]
    if not rows:
        return 0
    cols = []
    for r in rows:
        for c in r:
            if c not in cols:
                cols.append(c)

    def s(v):
        if v is None or (isinstance(v, float) and v != v):
            return None
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False, default=str)
        return str(v)

    data = [[s(r.get(c)) for c in cols] for r in rows]
    df = spark.createDataFrame(data, StructType([StructField(c, StringType(), True) for c in cols]))
    w = df.write.mode(mode).option("mergeSchema", "true")
    if mode == "overwrite":
        w = w.option("overwriteSchema", "true")
    w.saveAsTable(table)
    return len(rows)


# ---- prompts

DSL_GUIDE = """
EXPRESSION LANGUAGE (Python-like, nothing else is allowed)
- variables: rule inputs, names defined in "let", and `result` (only inside "post")
- arithmetic + - * /, comparisons == != < <= > >=, and/or/not, literals True/False
- functions: MIN(a,b,...), MAX(a,b,...), IS_NULL(x), COALESCE(x,y), IN(x,[...]), NOT_IN(x,[...]), ABS(x)
- literals: numbers written in full (2000000000, not 2e9 or "2 tỷ"), 'text', NULL
- NULL semantics: arithmetic with NULL gives NULL; any comparison with NULL is false; IN/NOT_IN on NULL are false

COMPILED RULE (JSON object)
{
  "rule_id": "...", "output": "<variable>",
  "inputs": {"<variable>": {"null": "ZERO|KEEP|UNSPECIFIED", "assume": "ZERO|KEEP" (only with UNSPECIFIED),
                            "kind": "amount|count|ratio|category", "values": [...] (category only)}},
  "let": [["name", "expr"], ...],
  "overrides": [{"when": "cond", "then": "expr", "src": "..."}],     checked BEFORE table/result
  "table": [{"when": "cond", "then": "expr"}],                        first match wins, keep document order
  "default": "expr" or null,                                          when no table row matches ("TH còn lại")
  "result": "expr",                                                   formula, or boolean for gate rules
  "post": [{"when": "result < 0", "then": "0"} | {"round": "floor", "unit": 1000000}],
  "test_hints": {"ignored_inputs": [...]},
  "notes": [{"severity": "BLOCKER|MAJOR|MINOR|INFO", "type": "AMBIGUOUS|CONFLICT|MISSING|MISMATCH|REDUNDANT",
             "text": "...", "question": "question for the BA"}]
}
"""

SKELETON_SYSTEM = """You read a credit-policy requirement document (Vietnamese prose, formulas and tables) and
describe its calculation FLOW as JSON. You never compute numbers and you never fix the policy.

Return JSON only:
{"flow_name": "...",
 "stages": [{"stage_id": "S0", "name": "...", "type": "ROUTING_GATE|KO_GATE|CALC",
             "on_fail": {"<output field>": "<value>"}, "reason_field": "<field or null>",
             "rules": [{"rule_id": "S0_R01", "name": "...", "output": "<variable>",
                        "output_type": "GATE|INTERMEDIATE|FINAL", "reason_code": "<code or null>",
                        "section": "<heading of the document part that defines it>"}]}],
 "final_outputs": ["..."],
 "notes": [{"severity": "BLOCKER|MAJOR|MINOR|INFO", "type": "...", "text": "...", "question": "..."}]}

Rules:
1. Stages in the order the document applies them. ROUTING_GATE = conditions to enter this flow.
   KO_GATE = conditions that reject the customer (usually with reason codes). CALC = calculations, allocations.
2. Exactly one rule per computed variable. Gate rules output a boolean that is TRUE when the customer PASSES;
   name it pass_<topic>. One gate rule per condition that has its own reason code.
3. Use the variable names written in the document. If something is computed without a name, invent snake_case
   and add a note. Constants (e.g. rate = 1) are rules too. If two names are said to be equal, make one rule
   per name (the second equals the first).
4. output_type: FINAL = returned at the end of the flow; INTERMEDIATE = used by later rules; GATE = gate flags.
5. on_fail: outputs the document says to return when that gate fails (e.g. cc_approval_result = REJECT, is_ko = Y).
   reason_field: the field that receives the reason codes. Leave on_fail empty if the document does not say.
6. notes: every variable used but never defined, missing reason code, text that disagrees with its formula,
   suspicious copy-paste, missing NULL handling, overlapping or missing table rows, unclear units or references.
"""

COMPILE_SYSTEM = f"""You compile selected rules of a credit-policy flow into an executable JSON form that a
deterministic oracle runs. You never compute numbers.
{DSL_GUIDE}
HOW TO COMPILE
1. For each requested rule (rule_id, output, stage type) find its definition in the document and return one
   compiled object with exactly that rule_id and output.
2. Gate rules (stage KO_GATE / ROUTING_GATE): "result" is a boolean expression, TRUE = customer passes.
3. Convert units: triệu = 1000000, tỷ = 1000000000. Percent 6.76% = 0.0676.
4. "inputs" lists every variable the expressions use, including variables produced by earlier rules (use the
   given names). Null policy only from the text ("= null -> 0" is ZERO); if the text is silent use UNSPECIFIED
   with the most literal assume, and add a note.
5. Special rules returning a fixed value for an input condition are overrides; conditions on the computed value
   are post steps. "TH còn lại" is the default (or an explicit exclusion row). Keep table rows in document order.
6. Notes for anything contradictory, overlapping, missing, mismatched between text and formula, or unclear.
7. Return JSON only: {{"rules": [...]}}.
"""

COMPILE_EXAMPLE_DOC = """### Điều kiện lọc
#### Tuổi KH (age) từ 20 đến 68. Nếu vi phạm aip_failure_reason = RS_37
### Tính hạn mức
#### Calculate 01 - Hạn mức theo AUM 6M (usc_limit_by_aum_l6m)
Formula: (td_avg_l180d_t1 + bond_avg_l180d_t1) * 0.1
Nếu kết quả < 0 trả 0"""

COMPILE_EXAMPLE_REQ = [
    {"rule_id": "S2_R01", "output": "pass_age", "stage_type": "KO_GATE", "reason_code": "RS_37"},
    {"rule_id": "S3_R01", "output": "usc_limit_by_aum_l6m", "stage_type": "CALC"}]

COMPILE_EXAMPLE_OUT = {"rules": [
    {"rule_id": "S2_R01", "output": "pass_age",
     "inputs": {"age": {"null": "UNSPECIFIED", "assume": "KEEP", "kind": "count"}},
     "result": "age >= 20 and age <= 68",
     "notes": [{"severity": "MAJOR", "type": "AMBIGUOUS", "text": "20 and 68 read as inclusive; NULL age not specified.",
                "question": "Are 20 and 68 included? What happens when age is NULL?"}]},
    {"rule_id": "S3_R01", "output": "usc_limit_by_aum_l6m",
     "inputs": {"td_avg_l180d_t1": {"null": "UNSPECIFIED", "assume": "ZERO", "kind": "amount"},
                "bond_avg_l180d_t1": {"null": "UNSPECIFIED", "assume": "ZERO", "kind": "amount"}},
     "result": "(td_avg_l180d_t1 + bond_avg_l180d_t1) * 0.1",
     "post": [{"when": "result < 0", "then": "0"}],
     "notes": [{"severity": "MAJOR", "type": "MISSING", "text": "NULL inputs not specified.",
                "question": "Is a NULL balance treated as 0?"}]}]}


def skeleton_messages(doc_text, feature_names):
    feats = ", ".join(sorted(feature_names)) or "(none)"
    return [{"role": "system", "content": SKELETON_SYSTEM},
            {"role": "user", "content": f"XML feature names mentioned in the document: {feats}\n\nDocument:\n{doc_text}"}]


def compile_messages(doc_text, requests, known_names):
    return [{"role": "system", "content": COMPILE_SYSTEM},
            {"role": "user", "content": "Document:\n" + COMPILE_EXAMPLE_DOC + "\n\nCompile:\n"
                                        + json.dumps(COMPILE_EXAMPLE_REQ, ensure_ascii=False)},
            {"role": "assistant", "content": json.dumps(COMPILE_EXAMPLE_OUT, ensure_ascii=False)},
            {"role": "user", "content": "Known variable names: " + ", ".join(sorted(known_names))
                                        + "\n\nDocument:\n" + doc_text + "\n\nCompile:\n"
                                        + json.dumps(requests, ensure_ascii=False)}]


SEED_SYSTEM = """You are a senior credit-risk tester. Design realistic customer profiles (seeds) for a credit flow
with gates and calculations. A deterministic search later nudges one or two fields of your seeds to reach exact
boundaries and an oracle computes every expected result, so do not do precise arithmetic: place customers in the
right REGION (which gate passes or fails, which branch fires, which value wins MIN/MAX, which cap binds).

Return JSON only: {"seeds": [{"name": "short Vietnamese business name", "intent": "what it aims at",
"values": {"<every leaf input>": number | "text" | null}}]}.
Give every leaf input a value. About 3 of 4 seeds must pass every gate; the others fail one specific gate each.
Cover: different programs/segments, small and large balances, with and without payroll, NULLs, cap-binding cases."""


def seed_messages(flow, open_goals, n=8):
    stages = [{"stage_id": st["stage_id"], "type": st.get("type"), "name": st.get("name"),
               "rules": [{k: s.get(k) for k in ("rule_id", "output", "let", "overrides", "table", "result", "post")}
                         for s in ms]} for st, ms in flow.stages]
    leaves = {k: {"kind": v.get("kind"), "values": v.get("values")} for k, v in flow.leaves.items()}
    body = {"stages": stages, "leaf_inputs": leaves, "goals_not_reached_yet": open_goals[:80], "how_many_seeds": n}
    return [{"role": "system", "content": SEED_SYSTEM},
            {"role": "user", "content": json.dumps(body, ensure_ascii=False, default=str)}]


# ---- validate

def validate_skeleton(d):
    errs = []
    if not isinstance(d, dict) or not isinstance(d.get("stages"), list) or not d["stages"]:
        return ["top level must be {\"stages\": [...], ...}"]
    ids, outs = set(), set()
    for st in d["stages"]:
        if st.get("type") not in ("ROUTING_GATE", "KO_GATE", "CALC"):
            errs.append(f"stage {st.get('stage_id')}: type must be ROUTING_GATE|KO_GATE|CALC")
        for r in st.get("rules") or []:
            if not r.get("rule_id") or not r.get("output"):
                errs.append(f"stage {st.get('stage_id')}: every rule needs rule_id and output")
                continue
            if r["rule_id"] in ids:
                errs.append(f"duplicate rule_id {r['rule_id']}")
            if r["output"] in outs:
                errs.append(f"variable {r['output']} produced twice; one rule per variable")
            ids.add(r["rule_id"])
            outs.add(r["output"])
    return errs


def validate_compiled(d, requests):
    if not isinstance(d, dict) or not isinstance(d.get("rules"), list):
        return ["top level must be {\"rules\": [...]}"]
    errs = []
    want = {r["rule_id"]: r for r in requests}
    got = {s.get("rule_id") for s in d["rules"]}
    if set(want) - got:
        errs.append(f"rules not compiled: {sorted(set(want) - got)}")
    for spec in d["rules"]:
        rid = spec.get("rule_id")
        if rid not in want:
            errs.append(f"unexpected rule_id {rid}")
            continue
        if spec.get("output") != want[rid]["output"]:
            errs.append(f"{rid}: output must be {want[rid]['output']}")
        if not isinstance(spec.get("inputs"), dict):
            errs.append(f"{rid}: inputs must be an object")
            continue
        for n, m in spec["inputs"].items():
            if (m or {}).get("null") not in ("ZERO", "KEEP", "UNSPECIFIED"):
                errs.append(f"{rid}.{n}: null must be ZERO|KEEP|UNSPECIFIED")
        if not spec.get("table") and spec.get("result") in (None, ""):
            errs.append(f"{rid}: needs 'table' or 'result'")
        scope = set(spec["inputs"])
        exprs = []
        for item in spec.get("let", []):
            var, e = item
            exprs.append(("let " + var, e, set(scope)))
            scope.add(var)
        for k in ("overrides", "table"):
            for i, r in enumerate(spec.get(k, [])):
                exprs += [(f"{k}[{i}].when", r.get("when", ""), scope), (f"{k}[{i}].then", r.get("then", ""), scope)]
        if spec.get("default") not in (None, ""):
            exprs.append(("default", str(spec["default"]), scope))
        if spec.get("result") not in (None, ""):
            exprs.append(("result", str(spec["result"]), scope))
        for i, st in enumerate(spec.get("post", [])):
            if "round" in st:
                if st.get("round") != "floor" or not st.get("unit"):
                    errs.append(f"{rid}: post[{i}] round must be floor with a unit")
                continue
            exprs += [(f"post[{i}].when", st.get("when", ""), scope | {"result"}),
                      (f"post[{i}].then", st.get("then", ""), scope | {"result"})]
        for where, e, sc in exprs:
            try:
                unknown = names(str(e)) - sc - {"True", "False"}
                if unknown:
                    errs.append(f"{rid}.{where}: names not declared in inputs {sorted(unknown)}")
            except DSLError as ex:
                errs.append(f"{rid}.{where}: {ex}")
    return errs


# ---- llm (rmd_llm only)

USAGE = []


@lru_cache(maxsize=1)
def get_llm():
    from rmd_llm import Connect
    return Connect(max_tokens=16000)


def ask_json(messages, validate=None, retries=2, label="", **kw):
    from rmd_llm import extract_json
    msgs = list(messages)
    problem = None
    for _ in range(retries + 1):
        resp = get_llm().chat(msgs, **kw)
        USAGE.append({"step": label, "input_tokens": resp.input_tokens, "output_tokens": resp.output_tokens,
                      "latency_s": resp.latency_s})
        text = resp.text
        try:
            data = extract_json(text)
            errors = validate(data) if validate else []
            if not errors:
                return data
            problem = "; ".join(errors)
        except ValueError as e:
            problem = str(e)
        msgs += [{"role": "assistant", "content": text},
                 {"role": "user", "content": f"Your JSON is invalid: {problem}. Return only the corrected JSON."}]
    raise ValueError(f"model did not return valid JSON: {problem}")


def usage_summary():
    tot_in = sum(u["input_tokens"] or 0 for u in USAGE)
    tot_out = sum(u["output_tokens"] or 0 for u in USAGE)
    return {"calls": len(USAGE), "input_tokens": tot_in, "output_tokens": tot_out, "by_step": list(USAGE)}
# ---- flow review

def flow_checks(flow, feature_names, skeleton_rules=()):
    issues = []

    def add(sev, typ, rid, text, question=""):
        issues.append({"severity": sev, "type": typ, "rule_id": rid, "text": text, "question": question})

    lower = {n.lower(): n for n in feature_names}
    stage_idx = {st["stage_id"]: i for i, (st, _) in enumerate(flow.stages)}
    producers = {}
    for s in flow.specs:
        producers.setdefault(s["output"], []).append(s)
    for out, ss in producers.items():
        if len(ss) > 1:
            add("MAJOR", "DUPLICATE_PRODUCER", ",".join(s["rule_id"] for s in ss), f"'{out}' được tạo bởi nhiều rule.")
    consumed = {}
    for s in flow.specs:
        for n in s["inputs"]:
            consumed.setdefault(n, []).append(s["rule_id"])
            if n in producers and stage_idx[producers[n][0]["stage_id"]] > stage_idx[s["stage_id"]]:
                add("BLOCKER", "FORWARD_DEPENDENCY", s["rule_id"],
                    f"{s['rule_id']} dùng '{n}' nhưng biến này được tính ở stage sau ({producers[n][0]['stage_id']}).")
    for leaf in flow.leaves:
        if leaf.lower() not in lower:
            cands = difflib.get_close_matches(leaf.lower(), list(lower), n=4, cutoff=0.6)
            add("BLOCKER", "MISSING_INPUT", ",".join(consumed.get(leaf, [])),
                f"'{leaf}' không phải feature XML và không có rule nào trong flow tạo ra.",
                f"Biến này lấy từ đâu (flow khác, hay map sang feature nào)? Tên gần giống: "
                f"{', '.join(lower[c] for c in cands) or 'không có'}")
    for s in flow.specs:
        if s["stage_type"] == "CALC" and s["output"] not in consumed and s["output"] not in flow.final_outputs:
            add("MINOR", "UNUSED_VARIABLE", s["rule_id"], f"'{s['output']}' được tính nhưng không rule nào dùng và không phải output cuối.")
        if s.get("output_type") == "FINAL" and s["output"] in consumed:
            add("INFO", "FINAL_ALSO_USED", s["rule_id"], f"'{s['output']}' là output cuối nhưng còn được rule khác dùng.")
        if s["stage_type"] == "KO_GATE" and not s.get("reason_code"):
            add("MAJOR", "MISSING_REASON_CODE", s["rule_id"], f"Điều kiện {s['rule_id']} chưa có mã lý do từ chối.")
    for st, members in flow.stages:
        if st.get("type") in GATE_TYPES and not st.get("on_fail"):
            add("MAJOR", "GATE_OUTPUT_UNDEFINED", st["stage_id"],
                f"Stage {st['stage_id']} ({st.get('name','')}): chưa quy định output khi không đạt.",
                "Không đạt thì trả gì (kết quả phê duyệt, mã lý do, các hạn mức)?")
    compiled = {s["rule_id"] for s in flow.specs}
    for r in skeleton_rules:
        if r["rule_id"] not in compiled:
            add("BLOCKER", "NOT_COMPILED", r["rule_id"], f"Rule {r['rule_id']} ({r['output']}) chưa dịch được, bị bỏ khỏi flow.")
    return issues


def variable_table(flow, feature_names):
    lower = {n.lower() for n in feature_names}
    consumers, thresholds, nulls = {}, {}, {}
    for s in flow.specs:
        for n, m in s["inputs"].items():
            consumers.setdefault(n, []).append(s["rule_id"])
            nulls.setdefault(n, set()).add(m.get("null", ""))
        for _, cond, _ in _conds_with_prefix(s):
            for var, lit in comparisons(cond):
                if var in s["inputs"]:
                    thresholds.setdefault(var, set()).add(fmt(lit))
    rows = []
    for name, meta in flow.leaves.items():
        rows.append({"variable": name, "role": "FEATURE" if name.lower() in lower else "MISSING_INPUT",
                     "stage": "", "producer": "", "description": "", "kind": meta.get("kind", ""),
                     "consumers": ",".join(consumers.get(name, [])), "null_policy": ",".join(sorted(nulls.get(name, []))),
                     "thresholds_used": ",".join(sorted(thresholds.get(name, []), key=lambda x: (len(x), x)))})
    for s in flow.specs:
        role = "GATE" if s["stage_type"] in GATE_TYPES else ("CONSTANT" if not s["inputs"] else s.get("output_type", "INTERMEDIATE"))
        rows.append({"variable": s["output"], "role": role, "stage": s["stage_id"], "producer": s["rule_id"],
                     "description": s.get("name", ""), "kind": "", "consumers": ",".join(consumers.get(s["output"], [])),
                     "null_policy": ",".join(sorted(nulls.get(s["output"], []))),
                     "thresholds_used": ",".join(sorted(thresholds.get(s["output"], []), key=lambda x: (len(x), x)))})
    return rows


# ---- pipeline steps (notebook run_backlog)

def _exists(spark, name):
    try:
        return spark.catalog.tableExists(name)
    except Exception:
        return False


def load_documents(manifest):
    text = "\n\n".join(read_text(p) for p in manifest["documents"])
    return text, _hash(text)


def _now():
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


def step_build_flow(spark, manifest, force=False, batch=6):
    T = lambda n: table(manifest, n)
    text, doc_hash = load_documents(manifest)
    fnames = {f["name"] for f in load_feature_dictionary(read_text(manifest["feature_dictionary"]))}
    if not force and _exists(spark, T("flow_spec")):
        rows = (spark.table(T("flow_spec")).where(f"doc_hash = '{doc_hash}'")
                .orderBy("created_at", ascending=False).limit(1).collect())
        if rows:
            r = rows[0]
            return {"doc_hash": doc_hash, "skeleton": json.loads(r.skeleton_json), "specs": json.loads(r.specs_json),
                    "compile_errors": json.loads(r.compile_errors or "[]"), "cached": True}
    tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", text))
    in_doc = sorted(n for n in fnames if n in tokens)
    skeleton = ask_json(skeleton_messages(text, in_doc), validate=validate_skeleton, label="đọc flow")
    reqs = [{"rule_id": r["rule_id"], "output": r["output"], "stage_type": st.get("type"),
             "output_type": r.get("output_type"), "reason_code": r.get("reason_code"), "section": r.get("section")}
            for st in skeleton["stages"] for r in st.get("rules", [])]
    known = set(in_doc) | {r["output"] for r in reqs}
    specs, errors = [], []
    for i in range(0, len(reqs), batch):
        chunk = reqs[i:i + batch]
        try:
            out = ask_json(compile_messages(text, chunk, known), validate=lambda d, c=chunk: validate_compiled(d, c),
                           label=f"dịch rule {i // batch + 1}")
            ids = {r["rule_id"] for r in chunk}
            specs += [s for s in out["rules"] if s.get("rule_id") in ids]
        except Exception as e:
            errors.append({"rules": [r["rule_id"] for r in chunk], "error": str(e)[:800]})
    write_rows(spark, [{"backlog_id": manifest["backlog_id"], "doc_hash": doc_hash,
                        "documents": json.dumps(manifest["documents"]),
                        "skeleton_json": json.dumps(skeleton, ensure_ascii=False),
                        "specs_json": json.dumps(specs, ensure_ascii=False),
                        "compile_errors": json.dumps(errors, ensure_ascii=False),
                        "model_service": get_llm().model_service, "created_at": _now()}], T("flow_spec"))
    return {"doc_hash": doc_hash, "skeleton": skeleton, "specs": specs, "compile_errors": errors, "cached": False}


def step_review(spark, manifest, built):
    T = lambda n: table(manifest, n)
    fnames = {f["name"] for f in load_feature_dictionary(read_text(manifest["feature_dictionary"]))}
    flow = Flow(built["skeleton"], built["specs"])
    sk_rules = [r for st in built["skeleton"]["stages"] for r in st.get("rules", [])]
    issues = [dict(n, rule_id=n.get("rule_id", "FLOW")) for n in built["skeleton"].get("notes", [])]
    issues += flow_checks(flow, fnames, sk_rules)
    issues += static_issues(flow.specs, None)
    for e in built.get("compile_errors", []):
        issues.append({"severity": "BLOCKER", "type": "COMPILE_ERROR", "rule_id": ",".join(e["rules"]),
                       "text": e["error"], "question": ""})
    nulls, rest = {}, []
    for i in issues:
        m = re.match(r"Behaviour when '([^']+)' is NULL is not specified \(oracle assumes (\w+)\)", i.get("text", ""))
        if i.get("type") == "NULL_UNSPECIFIED" and m:
            nulls.setdefault((m.group(1), m.group(2)), []).append(i["rule_id"])
        else:
            rest.append(i)
    for (var, assume), rids in sorted(nulls.items()):
        rest.append({"severity": "MAJOR", "type": "NULL_UNSPECIFIED", "rule_id": ",".join(sorted(set(rids))),
                     "text": f"Chưa quy định khi '{var}' là NULL; agent tạm coi là {'0' if assume == 'ZERO' else 'NULL'}.",
                     "question": f"Nếu {var} NULL thì tính như 0, trả NULL, hay từ chối?"})
    issues = rest
    order = {"BLOCKER": 0, "MAJOR": 1, "MINOR": 2, "INFO": 3}
    issues.sort(key=lambda i: order.get(i.get("severity"), 9))
    for n, i in enumerate(issues, 1):
        i["id"] = f"I{n:03d}"
    variables = variable_table(flow, fnames)
    meta = {"backlog_id": manifest["backlog_id"], "doc_hash": built["doc_hash"], "run_at": _now()}
    write_rows(spark, [{k: i.get(k, "") for k in ("id", "severity", "type", "rule_id", "text", "question")} for i in issues],
               T("flow_issue"), extra=meta)
    write_rows(spark, variables, T("flow_variable"), extra=meta)
    missing = [v["variable"] for v in variables if v["role"] == "MISSING_INPUT"]
    return flow, issues, variables, missing


def _seed_check(flow):
    def check(d):
        seeds = d.get("seeds") if isinstance(d, dict) else None
        if not seeds:
            return ["no seeds"]
        errs = []
        for s in seeds:
            miss = set(flow.leaves) - set(s.get("values", {}))
            if miss:
                errs.append(f"seed '{s.get('name')}' thiếu {sorted(miss)}")
        return errs
    return check


def _fill(flow, seeds):
    for s in seeds:
        s.setdefault("values", {})
        for leaf in flow.leaves:
            s["values"].setdefault(leaf, None)
    return seeds


def step_design(spark, manifest, flow, doc_hash, missing_inputs=(), budget=5000, targeted_round=True, log=print):
    import uuid
    T = lambda n: table(manifest, n)
    backlog = manifest["backlog_id"]
    seeds = []
    if _exists(spark, T("flow_seed")):
        rows = spark.table(T("flow_seed")).where(f"backlog_id = '{backlog}' AND doc_hash = '{doc_hash}'").collect()
        seeds = [{"name": r.name, "values": json.loads(r.values_json)} for r in rows]
    if not seeds:
        try:
            seeds = ask_json(seed_messages(flow, []), validate=_seed_check(flow), label="seed")["seeds"]
        except ValueError:
            seeds = ask_json(seed_messages(flow, []), label="seed")["seeds"]
        _fill(flow, seeds)
        write_rows(spark, [{"name": s["name"], "intent": s.get("intent", ""), "values_json": json.dumps(s["values"], ensure_ascii=False),
                            "origin": "LLM"} for s in seeds], T("flow_seed"),
                   extra={"backlog_id": backlog, "doc_hash": doc_hash, "created_at": _now()})
    _fill(flow, seeds)

    res = design(flow, seeds, missing_inputs=missing_inputs, budget=budget, log=log)
    open_goals = [g["description"] for g in res["goals"] if g["status"] != "COVERED"]
    if targeted_round and open_goals:
        try:
            extra = _fill(flow, ask_json(seed_messages(flow, open_goals, n=4), label="seed bổ sung")["seeds"])
            res2 = design(flow, seeds + extra, missing_inputs=missing_inputs, budget=budget, log=log)
            covered = lambda r: sum(g["status"] == "COVERED" for g in r["goals"])
            if covered(res2) > covered(res):
                res = res2
                write_rows(spark, [{"name": s["name"], "intent": s.get("intent", ""),
                                    "values_json": json.dumps(s["values"], ensure_ascii=False), "origin": "LLM_TARGETED"}
                                   for s in extra], T("flow_seed"),
                           extra={"backlog_id": backlog, "doc_hash": doc_hash, "created_at": _now()})
        except Exception as e:
            log(f"bỏ qua vòng seed bổ sung: {e}")

    run_id = str(uuid.uuid4())[:8]
    meta = {"backlog_id": backlog, "doc_hash": doc_hash, "run_id": run_id, "created_at": _now()}
    for rows, name in ((res["cases"], "flow_test_case"), (res["inputs"], "flow_tc_feature"),
                       (res["expected"], "flow_tc_expected"), (res["goals"], "flow_tc_coverage")):
        write_rows(spark, rows, T(name), extra=meta)
    return run_id, res


def step_export(spark, manifest, run_id):
    from pyspark.sql import functions as F
    T = lambda n: table(manifest, n)
    category = {}
    for f in load_feature_dictionary(read_text(manifest["feature_dictionary"])):
        category.setdefault(f["name"], f["category"])
    rename = {k: v["feature"] for k, v in (manifest.get("external_inputs") or {}).items()
              if isinstance(v, dict) and "feature" in v}
    long = spark.table(T("flow_tc_feature")).where(F.col("run_id") == run_id).toPandas()
    long["feature"] = long["feature"].replace(rename)
    long["category"] = long["feature"].map(category).fillna("UNMAPPED")
    unmapped = sorted(long.loc[long.category == "UNMAPPED", "feature"].unique())
    tables = []
    for cat, part in long[long.category != "UNMAPPED"].groupby("category"):
        wide = part.pivot(index="tc_id", columns="feature", values="value").reset_index()
        name = T(f"flow_tc_features_{re.sub(r'[^a-z0-9_]', '_', cat.lower())}")
        write_rows(spark, wide.to_dict("records"), name, mode="overwrite", extra={"run_id": run_id})
        tables.append(name)
    exp = (spark.table(T("flow_tc_expected")).where(F.col("run_id") == run_id)
           .groupBy("tc_id").pivot("output_field").agg(F.first("expected_value", ignorenulls=True)))
    exp.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(T("flow_tc_expected_wide"))
    tables.append(T("flow_tc_expected_wide"))
    return {"tables": tables, "unmapped": unmapped}

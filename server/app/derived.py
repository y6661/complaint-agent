"""V2 No.004：可配置的衍生特征。

在后台用「表达式树」把已登记的特征组合成新特征（比率、分桶、截断、比较、与或非、条件），不写代码、不执行任意脚本。
衍生特征是治理对象（lifecycle kind = derived_feature），同样走 草稿 → 测试 → 审批 → 影子 → 灰度 → 生产。

- 名字必须以 d_ 开头，不能和基础特征重名。
- 表达式只允许 OPS 里的算子；节点数 ≤ 60、深度 ≤ 8；不允许循环引用。
- 引用其他衍生特征或嵌套较深的算「高级特征」（level=advanced）：进入审批前必须写清说明和负责人。
- 计算：影子 / 灰度 / 生产版本都会算出值（只是值，不产生任何动作）。规则要进生产，它引用的衍生特征必须已经是生产版本
  （rule_publish 的检查负责）。
- 缺失：任一输入为 None 时结果用 spec.missing（默认 None），不抛异常。
"""
from __future__ import annotations

import math

from . import featurereg, lifecycle

PREFIX = "d_"
TYPES = ("float", "int", "bool", "str")
MAX_NODES, MAX_DEPTH = 60, 8
# 算子 → 参数个数（None = 任意多个，≥1）
OPS = {
    "add": None, "sub": 2, "mul": None, "div": 2, "ratio": 2, "min": None, "max": None, "neg": 1, "abs": 1, "log1p": 1,
    "clip": 1, "bucket": 1, "round": 1,
    "gt": 2, "gte": 2, "lt": 2, "lte": 2, "eq": 2, "ne": 2, "in": 1,
    "and": None, "or": None, "not": 1, "if": 3, "coalesce": None, "len": 1, "count_true": None,
}
OPS_CN = {"add": "相加", "sub": "相减", "mul": "相乘", "div": "相除（分母 0 视为缺失）", "ratio": "比率（分母 0 得 0）",
          "min": "最小", "max": "最大", "neg": "取负", "abs": "绝对值", "log1p": "log(1+x)", "clip": "截断到 [lo, hi]",
          "bucket": "按 edges 分桶，得桶序号", "round": "四舍五入（digits）", "gt": ">", "gte": "≥", "lt": "<", "lte": "≤",
          "eq": "=", "ne": "≠", "in": "属于 values", "and": "且", "or": "或", "not": "非", "if": "条件 ? 甲 : 乙",
          "coalesce": "第一个非空值", "len": "长度（列表/文本）", "count_true": "为真的个数"}


class _Missing(Exception):
    pass


def _walk(node, depth=0):
    yield node, depth
    if isinstance(node, dict) and "op" in node:
        for a in node.get("args", []):
            yield from _walk(a, depth + 1)


def refs(expr) -> set[str]:
    return {n["f"] for n, _ in _walk(expr) if isinstance(n, dict) and "f" in n}


def _catalog(include_states=("draft", "testing", "review", "shadow", "canary", "production", "deprecated")) -> dict[str, dict]:
    """每个衍生特征名取最新一个未归档版本。"""
    out: dict[str, dict] = {}
    for o in lifecycle.listing("derived_feature"):
        if o["status"] in include_states and o["key"] not in out:
            out[o["key"]] = o
    return out


def known(name: str) -> bool:
    return name.startswith(PREFIX) and name in _catalog()


def _check_expr(expr, where="expr"):
    nodes = list(_walk(expr))
    if len(nodes) > MAX_NODES:
        raise ValueError(f"表达式太复杂（{len(nodes)} 个节点，上限 {MAX_NODES}）")
    if max(d for _, d in nodes) > MAX_DEPTH:
        raise ValueError(f"表达式嵌套太深（上限 {MAX_DEPTH} 层）")
    for n, _ in nodes:
        if not isinstance(n, dict):
            raise ValueError(f"{where}：每个节点必须是对象")
        if "f" in n:
            if not isinstance(n["f"], str):
                raise ValueError(f"{where}：特征名必须是字符串")
            continue
        if "const" in n:
            if not isinstance(n["const"], (int, float, str, bool, type(None))):
                raise ValueError(f"{where}：常量只能是数字、文本、布尔或空")
            continue
        op = n.get("op")
        if op not in OPS:
            raise ValueError(f"{where}：不支持的算子 {op}")
        args = n.get("args", [])
        if not isinstance(args, list):
            raise ValueError(f"{where}：args 必须是列表")
        want = OPS[op]
        if (want is None and not args) or (want is not None and len(args) != want):
            raise ValueError(f"{where}：{op} 需要 {want or '至少 1'} 个参数")
        if op == "clip" and not (isinstance(n.get("lo"), (int, float)) and isinstance(n.get("hi"), (int, float)) and n["lo"] <= n["hi"]):
            raise ValueError(f"{where}：clip 需要数字 lo ≤ hi")
        if op == "bucket":
            e = n.get("edges")
            if not (isinstance(e, list) and e and all(isinstance(x, (int, float)) for x in e) and e == sorted(e)):
                raise ValueError(f"{where}：bucket 需要升序的数字 edges")
        if op == "in" and not isinstance(n.get("values"), list):
            raise ValueError(f"{where}：in 需要 values 列表")


def level(spec: dict) -> str:
    deep = max(d for _, d in _walk(spec["expr"])) > 3
    nested = any(r.startswith(PREFIX) for r in refs(spec["expr"]))
    return "advanced" if deep or nested else "basic"


def validate(spec: dict, key: str = ""):
    name = spec.get("name") or key
    if key and name != key:
        raise ValueError("衍生特征名必须与对象标识一致")
    if not name.startswith(PREFIX) or not name[2:].replace("_", "").isalnum():
        raise ValueError(f"衍生特征名必须以 {PREFIX} 开头，只含字母数字下划线")
    if featurereg.known(name) and name in featurereg.REGISTRY:
        raise ValueError("不能和基础特征重名")
    if spec.get("type") not in TYPES:
        raise ValueError(f"type 只能是 {'/'.join(TYPES)}")
    if "expr" not in spec:
        raise ValueError("缺少表达式 expr")
    _check_expr(spec["expr"])
    cat = _catalog()
    for r in refs(spec["expr"]):
        if r == name:
            raise ValueError("不能引用自己")
        if r.startswith(PREFIX):
            if r not in cat:
                raise ValueError(f"引用了不存在的衍生特征 {r}")
            if name in _closure(r, cat):
                raise ValueError(f"循环引用：{r} 依赖 {name}")
        elif r not in featurereg.REGISTRY and not featurereg.known(r):
            raise ValueError(f"引用了未登记的特征 {r}")


def _closure(name: str, cat: dict, seen=None) -> set[str]:
    seen = seen if seen is not None else set()
    o = cat.get(name)
    if not o or name in seen:
        return seen
    seen.add(name)
    for r in refs(o["spec"].get("expr", {})):
        if r.startswith(PREFIX):
            _closure(r, cat, seen)
    return seen


def _check(o: dict) -> list[str]:
    errs = []
    if level(o["spec"]) == "advanced" and o.get("_to") in ("review", "canary", "production"):
        if len((o["spec"].get("description") or "").strip()) < 10 or not (o["spec"].get("owner") or "").strip():
            errs.append("高级衍生特征需要写清说明（≥10 字）和负责人 owner")
    if o.get("_to") == "production":
        cat = _catalog(("production",))
        for r in refs(o["spec"]["expr"]):
            if r.startswith(PREFIX) and r not in cat:
                errs.append(f"依赖的衍生特征 {r} 还不是生产版本")
    return errs


# ---------------- 计算 ----------------
def _num(x):
    if x is None:
        raise _Missing
    if isinstance(x, bool):
        return int(x)
    if isinstance(x, (int, float)):
        return x
    raise _Missing


def _eval(n, f: dict):
    if "f" in n:
        return f.get(n["f"])
    if "const" in n:
        return n["const"]
    op, args = n["op"], n.get("args", [])
    if op == "coalesce":
        for a in args:
            v = _eval(a, f)
            if v is not None:
                return v
        return None
    if op == "if":
        return _eval(args[1], f) if _eval(args[0], f) else _eval(args[2], f)
    vals = [_eval(a, f) for a in args]
    if op in ("and", "or", "not", "count_true"):
        b = [bool(v) for v in vals]
        return {"and": all(b), "or": any(b), "not": not b[0], "count_true": sum(b)}[op]
    if op == "len":
        v = vals[0]
        if v is None:
            raise _Missing
        if not isinstance(v, (list, str, dict, set, tuple)):
            raise _Missing
        return len(v)
    if op in ("eq", "ne"):
        return (vals[0] == vals[1]) == (op == "eq")
    if op == "in":
        return vals[0] in n["values"]
    nums = [_num(v) for v in vals]
    if op == "add":
        return sum(nums)
    if op == "sub":
        return nums[0] - nums[1]
    if op == "mul":
        out = 1
        for v in nums:
            out *= v
        return out
    if op == "div":
        if nums[1] == 0:
            raise _Missing
        return nums[0] / nums[1]
    if op == "ratio":
        return nums[0] / nums[1] if nums[1] else 0.0
    if op == "min":
        return min(nums)
    if op == "max":
        return max(nums)
    if op == "neg":
        return -nums[0]
    if op == "abs":
        return abs(nums[0])
    if op == "log1p":
        if nums[0] <= -1:
            raise _Missing
        return math.log1p(nums[0])
    if op == "clip":
        return min(max(nums[0], n["lo"]), n["hi"])
    if op == "bucket":
        return sum(nums[0] >= e for e in n["edges"])
    if op == "round":
        return round(nums[0], int(n.get("digits", 0)))
    return {"gt": nums[0] > nums[1], "gte": nums[0] >= nums[1], "lt": nums[0] < nums[1], "lte": nums[0] <= nums[1]}[op]


def _cast(v, typ):
    if v is None:
        return None
    try:
        return {"float": float, "int": lambda x: int(round(x)) if isinstance(x, float) else int(x), "bool": bool, "str": str}[typ](v)
    except (TypeError, ValueError):
        return None


def compute(spec: dict, f: dict):
    try:
        v = _eval(spec["expr"], f)
    except (_Missing, TypeError, ValueError, ZeroDivisionError, OverflowError):
        v = None
    v = _cast(v, spec["type"])
    return spec.get("missing") if v is None else v


def live() -> list[dict]:
    """参与计算的版本：生产（未暂停）、灰度、影子。同名取「生产 > 灰度 > 影子」。按依赖顺序排好。"""
    rank = {"production": 0, "canary": 1, "shadow": 2}
    best: dict[str, dict] = {}
    for o in lifecycle.listing("derived_feature"):
        if o["status"] not in rank or (o["status"] == "production" and o["paused"]):
            continue
        if o["key"] not in best or rank[o["status"]] < rank[best[o["key"]]["status"]]:
            best[o["key"]] = o
    order, seen = [], set()

    def visit(k, stack=()):
        if k in seen or k not in best or k in stack:
            return
        for r in refs(best[k]["spec"]["expr"]):
            if r.startswith(PREFIX):
                visit(r, stack + (k,))
        seen.add(k)
        order.append(best[k])
    for k in sorted(best):
        visit(k)
    return order


def apply(f: dict) -> dict:
    """把衍生特征算进 f，返回 {名字: {value, status, version}} 供记录。"""
    out = {}
    for o in live():
        v = compute(o["spec"], f)
        f[o["key"]] = v
        out[o["key"]] = {"value": v, "status": o["status"], "version": o["version"]}
    return out


def preview(spec: dict, rows: list[dict]) -> dict:
    """在历史案件特征上试算（不写库）：值分布、缺失率。"""
    vals = [compute(spec, dict(r)) for r in rows]
    present = [v for v in vals if v is not None]
    num = [v for v in present if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return {"n": len(vals), "missing_rate": round(1 - len(present) / len(vals), 3) if vals else None,
            "min": min(num) if num else None, "max": max(num) if num else None,
            "mean": round(sum(num) / len(num), 4) if num else None,
            "true_rate": round(sum(1 for v in present if v is True) / len(present), 3) if present and all(isinstance(v, bool) for v in present) else None,
            "sample": vals[:20]}


def listing() -> list[dict]:
    out = []
    for k, o in sorted(_catalog().items()):
        out.append({"name": k, "type": o["spec"].get("type"), "group": "derived", "source": "衍生特征（后台配置）",
                    "logic": o["spec"].get("description", ""), "missing": str(o["spec"].get("missing")), "version": o["version"],
                    "status": o["status"], "level": level(o["spec"]), "refs": sorted(refs(o["spec"]["expr"]))})
    return out


lifecycle.register_validator("derived_feature", lambda spec, key="": validate(spec, key))
lifecycle.register_check("derived_feature", _check)

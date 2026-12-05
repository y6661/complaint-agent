"""V2 No.010：治理专用 DAG 工作流 —— 标准节点、变量传递、串并行、条件分支、调试追踪、强制安全闸门。

工作流是生命周期对象（kind=workflow，key=工作流名），保存 / 测试 / 发布 / 暂停 / 回滚都走统一生命周期。

规格（spec）：
  {"trigger": "manual" | "report",          # report：每个新举报初筛后以影子方式运行（只记录）
   "allow_llm": false,                       # 用到大模型节点必须显式声明（会产生费用）
   "nodes": [{"id": "n1", "type": "capability", "capability": "assets.match",
              "args": {"text": "$input.text"}},                       # $input.x / $<节点>.<路径> 引用上游输出
             {"id": "c1", "type": "condition", "expr": {...}},         # 表达式树（与衍生特征同一套白名单算子），变量名如 "n1.count"
             {"id": "g1", "type": "safety_gate", "args": {"case_id": "$input.case_id", "action": "execute", "penalty": "warn"}},
             {"id": "out", "type": "output", "args": {"...": "$n1.result"}}],
   "edges": [["n1", "c1"], ["c1", "g1", true]]}                         # 第三项：条件节点的分支（true / false）

标准节点：capability（只能调用接口注册中心登记的能力）、condition、safety_gate、merge、output。

强制安全要求（校验时拦截，不能绕过）：
- 写操作（write）和处罚（punish）能力节点，从入口到它的**每一条路径**上都必须经过安全闸门节点；
  闸门不放行时下游全部跳过。处罚能力本身内部仍走 rules.execute → review.gate（双锁、重处罚人工、急停）。
- 大模型（llm）节点要求 allow_llm=true；工作流里的 Agent 也不能调用处罚能力（capabilities 强制）。
- 影子 / 试跑模式下写操作、处罚、大模型节点都只模拟、不执行，不产生费用。
- 正式（live）运行只允许生产版本、且需要 release.production 权限的人发起。
- 进入灰度 / 生产前必须有一次针对当前版本规格的成功试跑（检查记录里留存）。

说明：产品设计提到原决策还有「八项发布校验」，可恢复的记录没有完整列出这八项名称。这里的校验是本系统的工程检查，
**不是那八项原清单**；原清单需要你重新确认后再补。
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import time

from . import capabilities, db, derived, lifecycle

NODE_TYPES = {"capability": "调用标准能力", "condition": "条件判断", "safety_gate": "安全闸门", "merge": "汇总", "output": "结果输出"}
MAX_NODES = 50
_POOL = cf.ThreadPoolExecutor(max_workers=6, thread_name_prefix="wf")

SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workflow TEXT, version INTEGER, spec_sha TEXT, mode TEXT, input TEXT, status TEXT,
  output TEXT, trace TEXT, ms INTEGER, actor TEXT, case_id INTEGER, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_wf_runs ON workflow_runs(workflow, created_at);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


def spec_sha(spec: dict) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _refs(v) -> set[str]:
    """参数里引用的上游节点（$node.path）。"""
    out = set()
    if isinstance(v, str) and v.startswith("$"):
        out.add(v[1:].split(".", 1)[0])
    elif isinstance(v, dict):
        for x in v.values():
            out |= _refs(x)
    elif isinstance(v, list):
        for x in v:
            out |= _refs(x)
    return out


def _graph(spec: dict):
    nodes = {n["id"]: n for n in spec["nodes"]}
    parents = {k: [] for k in nodes}
    children = {k: [] for k in nodes}
    for e in spec.get("edges", []):
        parents[e[1]].append(e[0])
        children[e[0]].append(e[1])
    return nodes, parents, children


def _topo(nodes, parents) -> list[list[str]]:
    indeg = {k: len(set(v)) for k, v in parents.items()}
    level = [k for k, d in indeg.items() if d == 0]
    out, seen = [], set()
    while level:
        out.append(sorted(level))
        seen |= set(level)
        nxt = []
        for k in nodes:
            if k not in seen and all(p in seen for p in parents[k]):
                nxt.append(k)
        level = [k for k in nxt if k not in seen]
    if len(seen) != len(nodes):
        raise ValueError("工作流存在环（只能是有向无环图）")
    return out


def _ancestors(k, parents, memo=None) -> set[str]:
    memo = memo if memo is not None else {}
    if k not in memo:
        memo[k] = set()
        for p in parents[k]:
            memo[k] |= {p} | _ancestors(p, parents, memo)
    return memo[k]


def _all_paths_gated(k, nodes, parents) -> bool:
    """从任一入口到 k 的每条路径都经过 safety_gate。"""
    ps = parents[k]
    if not ps:
        return False
    return all(nodes[p]["type"] == "safety_gate" or _all_paths_gated(p, nodes, parents) for p in ps)


def validate(spec: dict, key: str = ""):
    if not isinstance(spec, dict):
        raise ValueError("工作流规格必须是对象")
    bad = set(spec) - {"trigger", "allow_llm", "nodes", "edges", "note"}
    if bad:
        raise ValueError(f"不认识的配置项：{'、'.join(sorted(bad))}")
    if spec.get("trigger", "manual") not in ("manual", "report"):
        raise ValueError("trigger 只能是 manual 或 report")
    ns = spec.get("nodes")
    if not isinstance(ns, list) or not 1 <= len(ns) <= MAX_NODES:
        raise ValueError(f"节点数须为 1–{MAX_NODES}")
    ids = [n.get("id") for n in ns if isinstance(n, dict)]
    if len(ids) != len(ns) or len(set(ids)) != len(ids) or not all(isinstance(i, str) and i and i != "input" for i in ids):
        raise ValueError("每个节点必须有唯一的 id（不能叫 input）")
    for e in spec.get("edges", []):
        if not (isinstance(e, list) and len(e) in (2, 3) and e[0] in ids and e[1] in ids and e[0] != e[1]):
            raise ValueError(f"连线不合法：{e}")
        if len(e) == 3 and not isinstance(e[2], bool):
            raise ValueError("条件分支只能是 true / false")
    nodes, parents, children = _graph(spec)
    _topo(nodes, parents)
    memo: dict = {}
    for k, n in nodes.items():
        t = n.get("type")
        if t not in NODE_TYPES:
            raise ValueError(f"节点 {k}：未知类型 {t}")
        for r in _refs(n.get("args") or {}):
            if r != "input" and r not in _ancestors(k, parents, memo):
                raise ValueError(f"节点 {k} 引用了不是上游的节点 {r}")
        if t == "capability":
            cap = capabilities.REGISTRY.get(n.get("capability"))
            if not cap:
                raise ValueError(f"节点 {k}：能力 {n.get('capability')} 没有登记")
            if cap.side_effect in ("write", "punish") and not _all_paths_gated(k, nodes, parents):
                raise ValueError(f"节点 {k}（{cap.title}）是写操作或处罚，每条路径上都必须先经过安全闸门节点")
            if cap.side_effect == "llm" and not spec.get("allow_llm"):
                raise ValueError(f"节点 {k} 调用大模型，需要显式设置 allow_llm=true（会产生费用）")
        elif t == "condition":
            derived._check_expr(n.get("expr"), f"节点 {k}")
            for r in derived.refs(n["expr"]):
                src = r.split(".", 1)[0]
                if src != "input" and src not in _ancestors(k, parents, memo):
                    raise ValueError(f"节点 {k} 的条件引用了不是上游的节点 {src}")
        elif t == "safety_gate":
            a = n.get("args") or {}
            if a.get("action") not in ("execute", "dismiss") or "case_id" not in a:
                raise ValueError(f"节点 {k}：安全闸门需要 case_id 和 action（execute / dismiss）")
        for e in spec.get("edges", []):
            if len(e) == 3 and nodes[e[0]]["type"] != "condition":
                raise ValueError("只有条件节点的连线可以带分支")


def _get(path: str, ctx: dict):
    node, _, rest = path.partition(".")
    v = ctx.get(node)
    for part in rest.split(".") if rest else []:
        v = v.get(part) if isinstance(v, dict) else (v[int(part)] if isinstance(v, list) and part.isdigit() and int(part) < len(v) else None)
    return v


def _resolve(v, ctx):
    if isinstance(v, str) and v.startswith("$"):
        return _get(v[1:], ctx)
    if isinstance(v, dict):
        return {k: _resolve(x, ctx) for k, x in v.items()}
    if isinstance(v, list):
        return [_resolve(x, ctx) for x in v]
    return v


def _flat(ctx: dict) -> dict:
    out = {}

    def walk(prefix, v, depth=0):
        out[prefix] = v
        if isinstance(v, dict) and depth < 4:
            for k, x in v.items():
                walk(f"{prefix}.{k}", x, depth + 1)
    for k, v in ctx.items():
        walk(k, v)
    return out


def _gate(args: dict) -> dict:
    from . import review, rules
    case = rules.get_case(int(args["case_id"])) if args.get("case_id") is not None else None
    if not case:
        return {"allow": False, "reasons": ["案件不存在"]}
    g = review.gate(case, case.get("verdict") or {}, case.get("verification") or {}, args["action"], args.get("penalty"))
    return {"allow": g["allow"], "reasons": g["reasons"], "evidence_level": g.get("evidence_level")}


def _run_node(n: dict, ctx: dict, mode: str, actor: str) -> tuple[str, object, str]:
    t = n["type"]
    args = _resolve(n.get("args") or {}, ctx)
    if t == "condition":
        return "ok", bool(derived.compute({"type": "bool", "expr": n["expr"]}, _flat(ctx))), ""
    if t == "safety_gate":
        return "ok", _gate(args), ""
    if t in ("merge", "output"):
        return "ok", args, ""
    cap = capabilities.REGISTRY[n["capability"]]
    if mode != "live" and cap.side_effect in ("write", "punish", "llm"):
        return "simulated", {"simulated": True, "would_call": cap.name, "args": args}, ""
    try:
        r = capabilities.invoke(cap.name, args, {"caller": f"workflow:{actor}"[:60], "system": True, "agent": False,
                                                 "allow_llm": mode == "live"})
    except capabilities.CapabilityError as e:
        return "error", None, str(e)
    if not r["ok"]:
        return ("ok" if r.get("fallback") else "error"), r.get("result"), r.get("error", "")
    return "ok", r["result"], ""


def run(spec: dict, inp: dict, actor: str, mode: str = "dry_run", name: str = "", version: int = 0, case_id: int | None = None) -> dict:
    """mode：dry_run（试跑）/ shadow（触发器影子运行）/ live（正式）。前两种不执行写、处罚、大模型节点。"""
    if mode not in ("dry_run", "shadow", "live"):
        raise ValueError("mode 不合法")
    validate(spec)
    nodes, parents, _ = _graph(spec)
    branch = {(e[0], e[1]): e[2] for e in spec.get("edges", []) if len(e) == 3}
    ctx: dict = {"input": inp}
    status: dict[str, str] = {}
    trace = []
    t0 = time.monotonic()
    for level in _topo(nodes, parents):
        todo = []
        for k in level:
            why = ""
            for p in parents[k]:
                if status.get(p) in ("skipped", "error"):
                    why = f"上游 {p} 未执行"
                elif nodes[p]["type"] == "condition" and (p, k) in branch and bool(ctx.get(p)) != branch[(p, k)]:
                    why = f"条件 {p} 不走这条分支"
                elif nodes[p]["type"] == "safety_gate" and not (ctx.get(p) or {}).get("allow"):
                    why = f"安全闸门 {p} 未放行"
                if why:
                    break
            if why:
                status[k] = "skipped"
                trace.append({"node": k, "type": nodes[k]["type"], "status": "skipped", "reason": why, "ms": 0})
            else:
                todo.append(k)
        futs = {k: _POOL.submit(_timed, nodes[k], dict(ctx), mode, actor) for k in todo}  # 同一层并行
        for k in todo:
            st, out, err, ms, args = futs[k].result()
            status[k] = st
            ctx[k] = out
            trace.append({"node": k, "type": nodes[k]["type"], "capability": nodes[k].get("capability"), "status": st,
                          "input": args, "output": _clip(out), "error": err, "ms": ms,
                          "side_effect": capabilities.REGISTRY[nodes[k]["capability"]].side_effect if nodes[k]["type"] == "capability" else ""})
    outs = {k: ctx.get(k) for k, n in nodes.items() if n["type"] == "output" and status.get(k) == "ok"}
    res_status = "error" if any(s == "error" for s in status.values()) else "ok"
    ms = int((time.monotonic() - t0) * 1000)
    rid = db.x("""INSERT INTO workflow_runs(workflow,version,spec_sha,mode,input,status,output,trace,ms,actor,case_id,created_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
               (name, version, spec_sha(spec), mode, json.dumps(inp, ensure_ascii=False, default=str)[:4000], res_status,
                json.dumps(outs, ensure_ascii=False, default=str)[:8000], json.dumps(trace, ensure_ascii=False, default=str)[:60000],
                ms, actor, case_id, db.now()))
    return {"id": rid, "status": res_status, "output": outs, "trace": trace, "ms": ms, "mode": mode,
            "path": [t["node"] for t in trace if t["status"] in ("ok", "simulated")]}


def _timed(n, ctx, mode, actor):
    t0 = time.monotonic()
    args = _resolve(n.get("args") or {}, ctx)
    try:
        st, out, err = _run_node(n, ctx, mode, actor)
    except Exception as e:  # noqa: BLE001 - 单个节点出错记录在追踪里
        st, out, err = "error", None, f"{type(e).__name__}: {e}"[:300]
    return st, out, err, int((time.monotonic() - t0) * 1000), _clip(args)


def _clip(v):
    s = json.dumps(v, ensure_ascii=False, default=str)
    return v if len(s) <= 2000 else s[:2000] + "…"


def runs(name: str = "", limit: int = 50) -> list[dict]:
    sql, args = "SELECT * FROM workflow_runs", ()
    if name:
        sql, args = sql + " WHERE workflow=?", (name,)
    rows = db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
    for r in rows:
        for k in ("input", "output", "trace"):
            try:
                r[k] = json.loads(r[k] or "null")
            except ValueError:
                pass
    return rows


def _check(o: dict) -> list[str]:
    if o.get("_to") not in ("canary", "production"):
        return []
    ok = db.one("SELECT id FROM workflow_runs WHERE workflow=? AND spec_sha=? AND mode='dry_run' AND status='ok' ORDER BY id DESC LIMIT 1",
                (o["key"], spec_sha(o["spec"])))
    return [] if ok else ["需要先对这个版本成功试跑一次（工作流编排页「试跑」）"]


def on_report(case: dict):
    """新举报初筛后：生产 / 灰度版本里 trigger=report 的工作流以影子方式运行，只记录，不改变案件去向。"""
    for o in lifecycle.listing("workflow"):
        if o["status"] != "production" or o["paused"] or o["spec"].get("trigger") != "report":
            continue
        cur = lifecycle.resolve("workflow", o["key"], case.get("no", "")) or o
        try:
            run(cur["spec"], {"case_id": case["id"], "text": case.get("reason", ""), "scenario": case.get("scenario", ""),
                              "accused": case.get("accused", "")}, "system:trigger", "shadow", cur["key"], cur["version"], case["id"])
        except Exception:  # noqa: BLE001
            pass


lifecycle.register_validator("workflow", validate)
lifecycle.register_check("workflow", _check)

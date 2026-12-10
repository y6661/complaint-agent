"""B 调查 Agent 的案件接入（替换 A 的第一步：影子运行）。

B 的调查循环在 research/plan_b/cognition.py：模型每轮只能提出假设、检验任务和结论，由引擎核对引用、权限和预算后
才执行；假设是否成立由引擎按检验结果判定，不由模型自己说。这里把它接到单个举报案件上：

- 工具：包装 A 的只读工具（investigator_tools.run_tool），同样受本案范围 Scope 限制。模型不能自己写编号，
  只能从本案对象清单里选（c1、m1 这样的别名），越界的对象根本不在可选项里。
- 证据：每次工具调用记入 B 的证据账本，原文摘录作为不可信数据给模型阅读。
- 结论：conclude 动作，violation / no_violation / unknown；引用的原话必须逐字出现在证据摘录里，否则被拒。
- 影子：AGENT_B_SHADOW=1 时，A 研判完成后在后台再跑一次 B，结论只写进 agent_b_shadow 表做对比，
  不改案件状态、不进分流、不处罚。默认关闭（会多花一份模型费用，记账用途 investigate_b）。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[2]
if (_ROOT / "b_core").is_dir() and str(_ROOT) not in sys.path:
    sys.path.append(str(_ROOT))  # 从 server/ 启动时也能找到 b_core 和 research/plan_b

import b_core
from b_core import prompt as b_prompt

from . import b_adapters as adapters
from . import community as cm
from . import config, db, investigator, investigator_tools as tools_impl, llm
from .policy import JUDGE_POLICY

log = logging.getLogger("agent_b")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_b_shadow (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, case_no TEXT, platform_id TEXT, scenario TEXT,
  a_decision TEXT, b_decision TEXT, agree INTEGER, b_rule TEXT, a_rule TEXT, quotes_verified INTEGER,
  stop_reason TEXT, rounds INTEGER, tool_calls INTEGER, report TEXT, error TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_b_shadow_case ON agent_b_shadow(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

# 提示词、信号说明、调查流程都在 b_core 内核；这里保留原来的名字，其他模块和测试照旧可用。
PROMPT = b_prompt.HEAD + JUDGE_POLICY + b_prompt.TAIL  # 未填社区名；实际调用用 b_core.system_prompt
TOOL_SIGNALS = b_core.TOOL_SIGNALS
normalize = b_core.normalize
ROLES, MAX_OBJECTS, ROUNDS, MAX_IDLE = b_core.ROLES, b_core.MAX_OBJECTS, b_core.ROUNDS, b_core.MAX_IDLE
PREFETCH, BACKGROUND = b_core.PREFETCH, b_core.BACKGROUND  # 预读证据 / 只作背景的工具：见 b_core/investigator.py
SYNC = False  # 测试用：影子运行改为同步执行
PLANNER = None  # 测试注入：替代真实模型的规划函数


def shadow_enabled() -> bool:
    return config.env("AGENT_B_SHADOW", "0") == "1"


# ---------------- 判例库（V2.4）----------------
# 复用向量知识库里人工定过的案件：violation（违规）/ normal（不违规）/ hard（人工和系统意见不一致、申诉改判）。
# 只用人工定案、人工标注和负责人导入的历史判例；合成数据、模型推断的不用。排除本案自己。按平台隔离。
PRECEDENT_KBS = ("violation", "normal", "hard")
PRECEDENT_SOURCES = ("staff_decided", "human_labeled", "imported")
PRECEDENT_MIN_COS = 0.3
PRECEDENT_K = 4


def precedents_available(case: dict) -> bool:
    pid = case.get("platform_id") or "default"
    return bool(db.one(f"""SELECT 1 FROM vec_items WHERE kb IN ({",".join("?" * len(PRECEDENT_KBS))}) AND status='active'
                           AND platform_id=? AND data_source IN ({",".join("?" * len(PRECEDENT_SOURCES))}) LIMIT 1""",
                       (*PRECEDENT_KBS, pid, *PRECEDENT_SOURCES)))


def precedents(case: dict) -> list[dict]:
    from . import vectors
    from .rules import _content_texts
    text = "\n".join(_content_texts(case))[:2000] or (case.get("reason") or "")
    if not text.strip():
        return []
    rows = vectors.search(text, PRECEDENT_KBS, k=PRECEDENT_K * 2, mode="hybrid", exclude_case=case.get("id"),
                          sources=PRECEDENT_SOURCES, platform=case.get("platform_id") or "default")
    out, seen = [], set()
    for r in rows:
        key = r["source_case"] or r["ref"]
        if r["cosine"] < PRECEDENT_MIN_COS or key in seen or r["label"] not in ("violation", "no_violation"):
            continue
        seen.add(key)
        meta = db.one("SELECT meta FROM vec_items WHERE id=?", (r["id"],)) or {}
        try:
            reason = (json.loads(meta.get("meta") or "{}").get("reason") or "")[:200]
        except ValueError:
            reason = ""
        out.append({**r, "reason": reason})
    return out[:PRECEDENT_K]


# ---------------- B 决定案件去向（V2.4，替换 A 的第 ③ 步）----------------
# AGENT_PRIMARY=b：由 B 研判、出结论，再走同一套复核（validate_verdict / verify）、分流和安全闸门；处罚仍要人工确认。
# B 出错时退回 A，A 保留不删；AGENT_PRIMARY=a（默认）时行为和以前一样（B 只在 AGENT_B_SHADOW=1 时影子运行）。
def primary() -> str:
    """当前由谁决定案件去向。B 版安装包（CA_EDITION=b）默认 B；AGENT_PRIMARY 明确写了就以它为准（后台接入引导里可切换）。"""
    default = "b" if config.env("CA_EDITION").lower() == "b" else "a"
    return "b" if (config.env("AGENT_PRIMARY") or default).lower() == "b" else "a"


def decide(case: dict) -> dict:
    """B 作为主研判：返回 A 格式的研判意见（交给 rules.validate_verdict）。同时把 B 的完整报告记进 agent_b_shadow 备查。"""
    report = investigate(case)
    v = to_verdict(case, report, primary=True)
    con = report.get("conclusion") or {}
    row = {"case_id": case["id"], "case_no": case["no"], "platform_id": case.get("platform_id") or "default",
           "scenario": case.get("scenario") or "", "a_decision": "", "a_rule": "", "created_at": db.now(),
           "b_decision": v["decision"], "b_rule": v.get("rule_id") or "", "agree": None, "quotes_verified": 0,
           "stop_reason": report.get("stop_reason"), "rounds": report.get("usage", {}).get("proposal", 0),
           "tool_calls": report.get("usage", {}).get("tool_credits", 0),
           "report": json.dumps({"primary": True, "conclusion": con, "hypotheses": report.get("hypotheses"),
                                 "rejections": report.get("rejections"), "trace": report.get("trace")},
                                ensure_ascii=False, default=str)[:200_000], "error": ""}
    db.x(f"INSERT INTO agent_b_shadow({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    return v


def _model_planner(case: dict):
    system = b_core.system_prompt(config.COMMUNITY_NAME, JUDGE_POLICY)

    def plan(context):
        token = llm.PURPOSE.set(("investigate_b", case.get("no", "")))
        try:
            return llm.get_llm().plan_b_turn(system, context, max_bytes=160_000, timeout=90, max_tokens=2000)
        finally:
            llm.PURPOSE.reset(token)

    return plan


def investigate(case: dict, planner=None) -> dict:
    """对一起举报跑一次 B 调查，返回 B 的完整报告（含 conclusion）。只读，不改案件。
    调查本身在 b_core 内核；这里只把本系统的数据接成插口（app/b_adapters.py）。"""
    from .rules import load_cfg

    scope = tools_impl.open_scope(case, load_cfg())
    scope.case = case
    return b_core.investigate(
        adapters.case_input(case), evidence=adapters.ForumEvidence(case, scope), rules=adapters.ForumRuleBook(scope),
        planner=planner or PLANNER or _model_planner(case),
        precedents=adapters.Precedents(case, precedents) if precedents_available(case) else None,
        platform_cases=adapters.PlatformCases(scope) if tools_impl.platform_cases_enabled(scope, case) else None)


def to_verdict(case: dict, report: dict, primary: bool = False) -> dict:
    """把 B 的结论换成 A 的意见格式，方便用同一套 validate_verdict / verify 核对和对比。
    primary=True（B 决定去向）时：B 自己给出结论、没有丢弃引文的，置信度记 0.9（可以走自动驳回等分流）；
    被引擎强制收尾、或有引文被丢弃的记 0.7（转人工）。B 没有自评置信度，这是按“结论是否完整”给的档位。"""
    con = report.get("conclusion") or {}
    decision = {"violation": "violation", "no_violation": "no_violation"}.get(con.get("decision"), "uncertain")
    evidence = []
    candidates = [(o["kind"], o["id"]) for o in report.get("objects", {}).values()]
    for q in con.get("quotes", []):
        needle = "".join(q["quote"].split())
        for kind, oid in candidates:
            texts = cm.all_versions(oid) if kind == "content" else [(cm.get_message(oid) or {}).get("content") or ""]
            if any(needle in "".join(t.split()) for t in texts):
                obj = cm.get_content(oid) if kind == "content" else cm.get_message(oid)
                author = obj.get("author") if kind == "content" else obj.get("sender")
                evidence.append({"source": kind, "id": oid, "quote": q["quote"],
                                 "role": "violation" if author == case.get("accused") else "context"})
                break
    conf = 0.5 if decision == "uncertain" else 0.8
    if primary and decision != "uncertain":
        clean = report.get("stop_reason") == "concluded" and not con.get("dropped_quotes")
        conf = 0.9 if clean else 0.7
    trace = [{"tool": t, "target": case.get("target_id")} for t in PREFETCH if t != "find_precedents"]
    return {"decision": decision, "rule_id": con.get("rule") or None, "evidence": evidence, "trace": trace,
            "confidence": conf, "summary": "B 调查结论" if primary else "B 调查结论（影子）",
            "reasoning": con.get("reason") or "", "conflicts": "" if con else "B 未给出结论",
            "follow_up": list(con.get("follow_up") or []),
            "scenario": case.get("scenario")}


def shadow(case: dict, a_verdict: dict) -> dict | None:
    """跑一次 B 并和 A 的意见对比，写进 agent_b_shadow。任何异常都只记录，不影响案件。"""
    from . import rules
    row = {"case_id": case["id"], "case_no": case["no"], "platform_id": case.get("platform_id") or "default",
           "scenario": case.get("scenario") or "", "a_decision": a_verdict.get("decision"), "a_rule": a_verdict.get("rule_id") or "",
           "created_at": db.now()}
    try:
        report = investigate(case)
        v, errs = rules.validate_verdict(to_verdict(case, report), rules.load_cfg())
        ver = rules.verify(case, v, errs)
        con = report.get("conclusion") or {}
        row.update(b_decision=v["decision"], b_rule=v.get("rule_id") or "", agree=int(v["decision"] == row["a_decision"]),
                   quotes_verified=int(bool(v["evidence"]) and all(e.get("quote_match") for e in ver.get("evidence", [])
                                                                    if isinstance(e, dict) and "quote_match" in e)),
                   stop_reason=report.get("stop_reason"), rounds=report.get("usage", {}).get("proposal", 0),
                   tool_calls=report.get("usage", {}).get("tool_credits", 0),
                   report=json.dumps({"conclusion": con, "verdict": v, "verification": {k: ver.get(k) for k in ("passed", "issues")},
                                      "hypotheses": report.get("hypotheses"), "problem_revisions": report.get("problem_revisions"),
                                      "rejections": report.get("rejections"), "trace": report.get("trace")},
                                     ensure_ascii=False, default=str)[:200_000], error="")
    except Exception as e:  # noqa: BLE001
        log.exception("agent B shadow failed for case %s", case.get("id"))
        row.update(b_decision="", b_rule="", agree=None, quotes_verified=0, stop_reason="error", rounds=0, tool_calls=0,
                   report="{}", error=f"{type(e).__name__}: {e}"[:300])
    cols = ",".join(row)
    db.x(f"INSERT INTO agent_b_shadow({cols}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    if row.get("b_decision") == "no_violation" and "watch_accused" in (v.get("follow_up") or []):
        try:  # 影子：B 的监测建议只进候选（风险资产 → 观察名单，待审核），人工审核后才生效
            from . import watch
            watch.start(case, "B 调查建议：证据不足或现阶段不违规，持续监测", "agent_b", approve=False)
        except Exception:  # noqa: BLE001
            log.exception("agent B watch suggestion failed for case %s", case.get("id"))
    return row


def maybe_shadow(case: dict, a_verdict: dict):
    """主流程在 A 交出意见后调用。没开影子时什么都不做；开了就在后台线程跑，不拖慢主流程。"""
    if not shadow_enabled():
        return None
    if SYNC:
        return shadow(case, a_verdict)
    threading.Thread(target=shadow, args=(case, a_verdict), daemon=True, name=f"agent-b-{case.get('id')}").start()
    return None


def stats(days: int = 30) -> dict:
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.q("SELECT a_decision, b_decision, agree, quotes_verified, error FROM agent_b_shadow WHERE created_at>=?", (since,))
    done = [r for r in rows if not r["error"]]
    matrix: dict = {}
    for r in done:
        matrix.setdefault(r["a_decision"] or "", {}).setdefault(r["b_decision"] or "", 0)
        matrix[r["a_decision"] or ""][r["b_decision"] or ""] += 1
    return {"enabled": shadow_enabled(), "runs": len(rows), "errors": len(rows) - len(done),
            "agree": sum(r["agree"] or 0 for r in done), "agree_rate": round(sum(r["agree"] or 0 for r in done) / len(done), 3) if done else None,
            "b_unknown": sum(r["b_decision"] == "uncertain" for r in done),
            "quotes_verified": sum(r["quotes_verified"] or 0 for r in done), "matrix": matrix}


def recent(limit: int = 100) -> list[dict]:
    return db.q("""SELECT id, case_id, case_no, platform_id, scenario, a_decision, b_decision, agree, a_rule, b_rule,
                   quotes_verified, stop_reason, rounds, tool_calls, error, created_at FROM agent_b_shadow
                   ORDER BY id DESC LIMIT ?""", (max(1, min(limit, 500)),))


def detail(sid: int) -> dict | None:
    r = db.one("SELECT * FROM agent_b_shadow WHERE id=?", (sid,))
    if r:
        r["report"] = json.loads(r["report"] or "{}")
    return r

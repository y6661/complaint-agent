"""A/B 对比评测：把合成举报（agent-b-eval/data/*.jsonl）导入独立的测试库，走一遍真实流程，和标准答案对比。

每条案件导入成一个独立的业务平台（编号 e0001…），用户名、帖子、私信都带平台前缀，案件之间互不干扰。
流程：规则初筛 → A 研判（investigator.py）→ B 影子调查（agent_b.py，同步运行）→ 复核/分流，
然后把 A、B 各自的结论和流程最终去向与 truth 对比，按类别、难度、规则覆盖、陷阱标签分组统计。

用法（在 server/ 目录下）：
  python -m tools.ab_eval --data ../agent-b-eval/data --limit 50          先试跑 50 条（按类别分层抽样），看费用和耗时
  python -m tools.ab_eval --data ../agent-b-eval/data                     全量
  python -m tools.ab_eval --data ../agent-b-eval/data --agents-on-all     规则层已直接处理的案件也让 A、B 各跑一次
  python -m tools.ab_eval --data ../agent-b-eval/data --offline --limit 20  不调模型，只检查导入和流程（A、B 都给“拿不准”）
  python -m tools.ab_eval --data ../agent-b-eval/data --reuse-a eval-out/full1/results.jsonl --ids S0001,S0002
                                                                          只重跑 B（改了 B 之后对比用，A 用旧结果，省一半费用）

结果写在 --out（默认 eval-out/ab-<时间>/）：results.jsonl（每案一行，可中断后加 --resume 续跑）和 report.md。
测试库在 --out/db/，不会碰正式数据库。需要 server/.env 里的 LLM_API_KEY（--offline 除外）。
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import random
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="A/B 研判对比评测")
    p.add_argument("--data", required=True, help="jsonl 目录或单个文件")
    p.add_argument("--out", default="", help="输出目录，默认 eval-out/ab-<时间>")
    p.add_argument("--limit", type=int, default=0, help="只跑 N 条（按类别分层抽样）")
    p.add_argument("--ids", default="", help="只跑这些 case_id，逗号分隔")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--workers", type=int, default=4, help="并发案件数")
    p.add_argument("--agents-on-all", action="store_true", help="规则层直接处理的案件也单独跑 A、B")
    p.add_argument("--offline", action="store_true", help="不调用模型：A、B 都用占位结论，只检查导入与流程")
    p.add_argument("--resume", action="store_true", help="跳过 --out/results.jsonl 里已有的案件")
    p.add_argument("--reuse-a", default="", help="只重跑 B：A 的结论和 tokens 取自这份旧 results.jsonl，A 不再调用模型"
                   "（报告里的“流程最终去向”因此不可用）")
    p.add_argument("--truth", default="", help="人工复核过的标准答案（如 ../eval/agent-b/reviewed/pilot50-aris.jsonl）："
                   "只跑其中的案件，并用它替换数据里自带的 truth 打分；配合 --report-only 可给旧结果重新打分")
    p.add_argument("--report-only", action="store_true", help="不跑案件，只用 --out/results.jsonl 里已完成的结果重出报告")
    return p.parse_args(argv)


ARGS = parse_args() if __name__ == "__main__" else None
OUT = Path(ARGS.out) if ARGS and ARGS.out else SERVER / "eval-out" / ("ab-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))

# 必须在导入 app 之前：独立测试库、关调度器、开 B 影子
if ARGS:
    os.environ["DATA_DIR"] = str(OUT / "db")
    os.environ["SCHEDULER_ENABLED"] = "0"
    os.environ["AGENT_B_SHADOW"] = "1"
    os.environ.setdefault("LLM_TRACE", "1")  # 评测库里逐步记下模型输入输出（llm_traces 表），正式环境默认不记
    if ARGS.offline:
        os.environ.setdefault("LLM_API_KEY", "offline")
    sys.path.insert(0, str(SERVER))

from app import agent_b, community as cm, db, investigator, platforms, rules  # noqa: E402

LOCK = threading.Lock()
TRANSIENT = re.compile(r"^(APITimeoutError|APIConnectionError|RateLimitError|InternalServerError)")


# ---------- 读数据 ----------

def load_cases(path: Path) -> list[dict]:
    files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
    out = []
    for f in files:
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as e:
                    raise SystemExit(f"{f.name} 第 {i} 行不是合法 JSON：{e}")
    return out


def load_truth(path: str) -> dict:
    """人工复核的标准答案：case_id → {decision, acceptable, note}。"""
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["case_id"]] = r
    return out


def reviewed(truth: dict, label: dict | None) -> dict:
    """用人工结论替换生成的 truth；规则编号只在人工也判违规时保留。"""
    if not label:
        return truth
    return {**truth, "decision": label["decision"], "acceptable": list(label.get("acceptable") or []),
            "rule_id": truth.get("rule_id") if label["decision"] == "violation" else None,
            "explanation": "人工复核：" + (label.get("note") or ""), "source": "reviewed"}


def pick(cases: list[dict], limit: int, seed: int) -> list[dict]:
    """按类别分层抽样，每类按占比取，至少 1 条。"""
    if not limit or limit >= len(cases):
        return cases
    rnd = random.Random(seed)
    groups = collections.defaultdict(list)
    for c in cases:
        groups[c.get("category", "")].append(c)
    out = []
    for cat, items in sorted(groups.items()):
        n = max(1, round(limit * len(items) / len(cases)))
        out += rnd.sample(items, min(n, len(items)))
    rnd.shuffle(out)
    return out[:limit]


# ---------- 导入 ----------

def pid_of(case_id: str) -> str:
    return "e" + "".join(ch for ch in case_id.lower() if ch.isalnum())[:30]


def import_case(c: dict) -> tuple[int, str]:
    """把一条合成案件导入成独立平台，返回（系统内案件 id, 平台编号）。续跑重做的案件换一个新平台，避免和上次的案件合并。"""
    base = pid = pid_of(c["case_id"])
    ns = lambda x: platforms.ns(pid, x)  # noqa: E731
    with LOCK:
        n = 1
        while platforms.get(pid):
            n += 1
            pid = f"{base}-r{n}"
        platforms.create(pid, f"评测 {c['case_id']}", "ab_eval")
    for u in c.get("users", []):
        db.x("""INSERT OR REPLACE INTO c_users(username,nickname,joined,level,status,credibility,reports_total,reports_valid,platform_id)
                VALUES(?,?,?,?,?,?,?,?,?)""",
             (ns(u["username"]), u.get("nickname", ""), u.get("joined", ""), u.get("level", 1), u.get("status", "normal"),
              u.get("credibility", 60), u.get("reports_total", 0), u.get("reports_valid", 0), pid))
    for p in c.get("posts", []):
        db.x("""INSERT OR REPLACE INTO c_posts(id,kind,parent_id,author,board,title,content,created_at,hidden,platform_id)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
             (ns(p["id"]), p.get("kind", "post"), ns(p.get("parent_id", "")), ns(p.get("author", "")), p.get("board", ""),
              p.get("title", ""), p.get("content", ""), p.get("created_at", ""), int(bool(p.get("hidden"))), pid))
    for e in c.get("edits", []):
        db.x("INSERT INTO c_post_edits(post_id,content,edited_at) VALUES(?,?,?)", (ns(e["post_id"]), e.get("content", ""), e.get("edited_at", "")))
    for m in c.get("messages", []):
        db.x("INSERT OR REPLACE INTO c_messages(id,sender,receiver,content,created_at,platform_id) VALUES(?,?,?,?,?,?)",
             (ns(m["id"]), ns(m["sender"]), ns(m["receiver"]), m.get("content", ""), m.get("created_at", ""), pid))
    for v in c.get("violations", []):
        db.x("INSERT INTO c_violations(user,rule,penalty,note,created_at,platform_id) VALUES(?,?,?,?,?,?)",
             (ns(v["user"]), v.get("rule", ""), v.get("penalty", ""), v.get("note", ""), v.get("created_at", ""), pid))
    r = c["report"]
    t = r.get("target") or {}
    case = rules.create_case(ns(r["reporter"]), None, t.get("id", ""), r.get("reason", ""), None, r.get("scenario") or "",
                             r.get("attachments") or [], platform=pid, target_kind=t.get("kind", "content"), external_id=c["case_id"])
    if r.get("reported_at"):  # 证据时间窗按举报时间算，而不是导入时间
        db.x("UPDATE cases SET created_at=? WHERE id=?", (r["reported_at"], case["id"]))
    return case["id"], pid


REUSE_A = None  # --reuse-a：case_id → 旧结果行
TRUTH = {}  # --truth：case_id → 人工复核结论


# ---------- 占位模型（--offline） ----------

def offline_a(case, *a, **k):
    return {"decision": "uncertain", "confidence": 0.3, "summary": "离线占位", "reasoning": "离线占位", "evidence": [],
            "scenario": case.get("scenario") or "", "trace": []}


def offline_b(ctx):
    return {"actions": [{"action": "conclude", "decision": "unknown", "rule": "", "reason": "离线占位", "hypotheses": [],
                         "support": [], "counter": [], "quotes": []}]}


# ---------- 跑一条 ----------

OUTCOME = {"executed": "violation", "dismissed": "no_violation", "pending_review": "human", "needs_evidence": "human",
           "merged": "merged", "investigating": "human"}


def _strip(pid: str, x: str) -> str:
    return platforms.strip_ns(pid, x or "") if x else ""


def _ev_ids(pid: str, evidence) -> list[str]:
    return [_strip(pid, e.get("id", "")) for e in (evidence or []) if isinstance(e, dict)]


def tokens_for(ref_like: str, purpose: str) -> int:
    r = db.one("SELECT COALESCE(SUM(prompt_tokens+completion_tokens),0) n FROM llm_calls WHERE purpose=? AND ref=?", (purpose, ref_like))
    return int(r["n"]) if r else 0


def run_one(c: dict) -> dict:
    t0 = time.time()
    row = {"case_id": c["case_id"], "category": c.get("category"), "difficulty": c.get("difficulty"),
           "rule_coverage": c.get("rule_coverage"), "traps": c.get("traps", []), "truth": c.get("truth", {})}
    try:
        cid, pid = import_case(c)
        row["cid"] = cid
        rules.process(cid)
        case = rules.get_case(cid)
        row["status"] = case["status"]
        row["outcome"] = OUTCOME.get(case["status"], case["status"])
        row["final_rule"] = case.get("final_rule") or ""
        row["route_reason"] = (case.get("route_reason") or "")[:200]
        v = case.get("verdict") or {}
        pre = case.get("prescreen") or {}
        row["rules_next"] = pre.get("next")
        row["hard_hits"] = [h.get("id") for h in pre.get("hard_hits") or [] if isinstance(h, dict)]
        a_ran = bool(v) and v.get("source") != "hard_rule" and any(
            x["action"] == "研判意见" for x in db.q("SELECT action FROM audit WHERE case_id=?", (cid,)))
        if a_ran:
            row["a"] = {"decision": v.get("decision"), "rule": v.get("rule_id") or "", "confidence": v.get("confidence"),
                        "evidence": _ev_ids(pid, v.get("evidence")), "via": "pipeline"}
        elif ARGS.agents_on_all:
            raw = investigator.investigate(case)
            av, _ = rules.validate_verdict(raw, rules.load_cfg())
            row["a"] = {"decision": av.get("decision"), "rule": av.get("rule_id") or "", "confidence": av.get("confidence"),
                        "evidence": _ev_ids(pid, av.get("evidence")), "via": "direct"}
            agent_b.shadow(rules.get_case(cid), av)
        b = db.one("SELECT * FROM agent_b_shadow WHERE case_id=? ORDER BY id DESC LIMIT 1", (cid,))
        if b:
            rep = json.loads(b["report"] or "{}")
            bv = rep.get("verdict") or {}
            row["b"] = {"decision": b["b_decision"], "rule": b["b_rule"] or "", "quotes_verified": b["quotes_verified"],
                        "stop_reason": b["stop_reason"], "rounds": b["rounds"], "tool_calls": b["tool_calls"],
                        "evidence": _ev_ids(pid, bv.get("evidence")), "error": b["error"] or "",
                        "reason": ((rep.get("conclusion") or {}).get("reason") or "")[:300],
                        "follow_up": list((rep.get("conclusion") or {}).get("follow_up") or []),
                        # 深挖：有假设真的被检验过；backed：结论依据的假设全部被检验支持（检验确实参与了判断）
                        "deep": any(h.get("tests") for h in rep.get("hypotheses") or []),
                        "backed": bool((rep.get("conclusion") or {}).get("hypotheses")) and all(
                            h.get("status") == "supported" for h in rep.get("hypotheses") or []
                            if h.get("id") in ((rep.get("conclusion") or {}).get("hypotheses") or [])),
                        "rejections": [f"{x.get('action', '?')}｜{x.get('detail') or x.get('reason')}" for x in rep.get("rejections") or []]}
        row["tokens"] = {"a": tokens_for(case["no"], "investigate"), "b": tokens_for(case["no"], "investigate_b")}
        if REUSE_A is not None:  # 只重跑 B：A 换成旧结果
            prev = REUSE_A.get(c["case_id"]) or {}
            row["a"] = prev.get("a")
            row["tokens"]["a"] = (prev.get("tokens") or {}).get("a", 0)
            row["a_reused"] = True
            for k in ("status", "outcome", "final_rule", "route_reason"):
                row[k] = prev.get(k, row.get(k))
        # 模型调用失败（余额不足、限流、网络）会被流程接住转人工，这里单独标成出错，续跑时会重做
        bad = [x for x in db.q("SELECT error FROM llm_calls WHERE ref=? AND ok=0 AND purpose IN ('investigate','investigate_b')",
                               (case["no"],)) if not TRANSIENT.search(x["error"] or "")]  # 重试后成功的临时错误不算
        if bad:
            row["error"] = f"模型调用失败 {len(bad)} 次：{(bad[0]['error'] or '')[:160]}"
    except Exception as e:  # noqa: BLE001
        row["error"] = f"{type(e).__name__}: {e}"
        row["traceback"] = traceback.format_exc()[-1500:]
    row["seconds"] = round(time.time() - t0, 1)
    return row


# ---------- 打分 ----------

def correct(pred: str | None, truth: dict) -> bool | None:
    if pred is None:
        return None
    if pred == "unknown":
        pred = "uncertain"
    return pred == truth.get("decision") or pred in (truth.get("acceptable") or [])


def score(row: dict, who: str) -> dict | None:
    x = row.get(who)
    if not x:
        return None
    t = row["truth"]
    d = "uncertain" if x["decision"] == "unknown" else x["decision"]
    keys = {k.get("id") for k in t.get("key_evidence") or []}
    return {"ok": correct(d, t), "decision": d,
            "rule_ok": (x.get("rule") == t.get("rule_id")) if d == "violation" and t.get("decision") == "violation" and t.get("rule_id") else None,
            "missed": t.get("decision") == "violation" and d == "no_violation" and "no_violation" not in (t.get("acceptable") or []),
            "false_hit": t.get("decision") == "no_violation" and d == "violation" and "violation" not in (t.get("acceptable") or []),
            "evidence_hit": bool(keys & set(x.get("evidence") or [])) if keys and d == "violation" else None}


def pct(a: int, b: int) -> str:
    return f"{a / b:.0%}" if b else "—"


def summarize(rows: list[dict]) -> str:
    rows = [r for r in rows if "error" not in r]
    both = [r for r in rows if r.get("a") and r.get("b")]
    L = [f"# A/B 对比评测报告\n", f"生成时间：{dt.datetime.now():%Y-%m-%d %H:%M}　案件数：{len(rows)}　"
         f"A、B 都有结论：{len(both)}\n"]

    def block(title: str, subset: list[dict]):
        sa = [score(r, "a") for r in subset]
        sb = [score(r, "b") for r in subset]
        n = len(subset)
        f = lambda xs, k: sum(1 for s in xs if s and s[k])  # noqa: E731
        g = lambda xs, k: sum(1 for s in xs if s and s[k] is not None)  # noqa: E731
        L.append(f"\n## {title}（{n} 条）\n")
        L.append("| 指标 | A 研判 | B 调查 |\n|---|---:|---:|")
        L.append(f"| 结论正确 | {pct(f(sa, 'ok'), n)} | {pct(f(sb, 'ok'), n)} |")
        L.append(f"| 违规判对规则 | {pct(f(sa, 'rule_ok'), g(sa, 'rule_ok'))} | {pct(f(sb, 'rule_ok'), g(sb, 'rule_ok'))} |")
        L.append(f"| 漏判（应违规判正常） | {f(sa, 'missed')} | {f(sb, 'missed')} |")
        L.append(f"| 错判（正常判违规） | {f(sa, 'false_hit')} | {f(sb, 'false_hit')} |")
        L.append(f"| 判违规时引到关键证据 | {pct(f(sa, 'evidence_hit'), g(sa, 'evidence_hit'))} | {pct(f(sb, 'evidence_hit'), g(sb, 'evidence_hit'))} |")
        for who, ss in (("A", sa), ("B", sb)):
            c = collections.Counter(s["decision"] for s in ss if s)
            L.append(f"| {who} 结论分布 | " + "，".join(f"{k} {v}" for k, v in c.most_common()) + " | |" if who == "A"
                     else f"| {who} 结论分布 | | " + "，".join(f"{k} {v}" for k, v in c.most_common()) + " |")

    block("总体（A、B 都跑了的案件）", both)
    base = sum(1 for r in both if correct("uncertain", r["truth"]))
    L.append(f"\n参照：如果一律回答“拿不准”，正确率是 {pct(base, len(both))}（标准答案里有些案件把拿不准也算对）。"
             "所以看正确率时要同时看结论分布和漏判、错判。")

    def grouped(title: str, key):
        L.append(f"\n## 按{title}\n\n| {title} | 条数 | A 正确 | B 正确 | A 漏判 | B 漏判 | A 错判 | B 错判 |\n|---|---:|---:|---:|---:|---:|---:|---:|")
        groups = collections.defaultdict(list)
        for r in both:
            for k in key(r):
                groups[k].append(r)
        for k, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            sa, sb = [score(r, "a") for r in rs], [score(r, "b") for r in rs]
            f = lambda xs, kk: sum(1 for s in xs if s and s[kk])  # noqa: E731
            L.append(f"| {k} | {len(rs)} | {pct(f(sa, 'ok'), len(rs))} | {pct(f(sb, 'ok'), len(rs))} | {f(sa, 'missed')} | "
                     f"{f(sb, 'missed')} | {f(sa, 'false_hit')} | {f(sb, 'false_hit')} |")

    grouped("类别", lambda r: [r["category"]])
    grouped("难度", lambda r: [r["difficulty"]])
    grouped("规则覆盖", lambda r: [r["rule_coverage"]])
    grouped("陷阱", lambda r: r["traps"] or ["(无)"])

    L.append("\n## 流程最终去向（规则 + A + 复核，B 只影子）\n\n| 去向 | 条数 | 其中标准答案为违规 | 不违规 | 拿不准 |\n|---|---:|---:|---:|---:|")
    oc = collections.defaultdict(collections.Counter)
    for r in rows:
        oc[r.get("outcome", "?")][r["truth"].get("decision")] += 1
    for k, c in sorted(oc.items(), key=lambda kv: -sum(kv[1].values())):
        L.append(f"| {k} | {sum(c.values())} | {c['violation']} | {c['no_violation']} | {c['uncertain']} |")
    auto_wrong = [r for r in rows if r.get("outcome") == "violation" and r["truth"].get("decision") == "no_violation"]
    auto_miss = [r for r in rows if r.get("outcome") == "no_violation" and r["truth"].get("decision") == "violation"]
    rc = [r for r in rows if r["rule_coverage"] == "rule_clear"]
    L.append(f"\n标准答案标为“规则可直接判”的 {len(rc)} 条里，规则层直接处理了 {sum(1 for r in rc if r.get('rules_next') != 'investigate')} 条，"
             f"命中过硬规则的 {sum(1 for r in rc if r.get('hard_hits'))} 条。")
    L.append(f"\n自动处罚但标准答案不违规：{len(auto_wrong)} 条 {' '.join(r['case_id'] for r in auto_wrong[:30])}")
    L.append(f"\n自动驳回但标准答案违规：{len(auto_miss)} 条 {' '.join(r['case_id'] for r in auto_miss[:30])}")

    L.append("\n## 费用与耗时\n")
    ta = sum(r.get("tokens", {}).get("a", 0) for r in rows)
    tb = sum(r.get("tokens", {}).get("b", 0) for r in rows)
    secs = sorted(r["seconds"] for r in rows)
    L.append(f"- A 共 {ta:,} tokens，平均每案 {ta // max(1, sum(1 for r in rows if r.get('a'))):,}")
    L.append(f"- B 共 {tb:,} tokens，平均每案 {tb // max(1, sum(1 for r in rows if r.get('b'))):,}")
    if secs:
        L.append(f"- 每案耗时中位数 {secs[len(secs) // 2]} 秒，最长 {secs[-1]} 秒")
    stops = collections.Counter(r["b"]["stop_reason"] for r in rows if r.get("b"))
    L.append("- B 停止原因：" + "，".join(f"{k} {v}" for k, v in stops.most_common()))

    deep = [r for r in rows if (r.get("b") or {}).get("deep")]
    if deep:
        L.append(f"- B 深挖（有假设被检验）{len(deep)} 条，其中结论依据的假设被检验支持 {sum(r['b'].get('backed', False) for r in deep)} 条")
    fu = collections.Counter(x for r in rows for x in (r.get("b") or {}).get("follow_up") or [])
    if fu:
        L.append("- B 后续建议：" + "，".join(f"{k} {v}" for k, v in fu.most_common()))

    def lst(title, pred):
        hits = [r for r in both if pred(r)]
        L.append(f"\n## {title}（{len(hits)} 条）\n")
        for r in hits[:40]:
            L.append(f"- {r['case_id']} [{r['category']}/{r['difficulty']}] 标准 {r['truth'].get('decision')} {r['truth'].get('rule_id') or ''}"
                     f"，A {r['a']['decision']} {r['a']['rule']}，B {r['b']['decision']} {r['b']['rule']}：{r['b'].get('reason', '')[:80]}")

    lst("B 漏判（最需要看）", lambda r: score(r, "b")["missed"])
    lst("B 错判", lambda r: score(r, "b")["false_hit"])
    lst("A 对、B 错", lambda r: score(r, "a")["ok"] and not score(r, "b")["ok"])
    lst("B 对、A 错", lambda r: score(r, "b")["ok"] and not score(r, "a")["ok"])
    rej = collections.Counter(x for r in rows for x in (r.get("b") or {}).get("rejections", []))
    if rej:
        L.append(f"\n## B 被拒的动作（共 {sum(rej.values())} 次，按原因）\n")
        L += [f"- {n} 次　{k}" for k, n in rej.most_common(15)]
    errs = [r for r in rows if r.get("b", {}).get("error")]
    if errs:
        L.append(f"\n## B 运行出错（{len(errs)} 条）\n")
        L += [f"- {r['case_id']}：{r['b']['error'][:120]}" for r in errs[:20]]
    return "\n".join(L) + "\n"


def needs_redo(r: dict) -> bool:
    """旧版结果里没标出错、但模型其实没跑成的案件：A、B 都没有结论，或 B 因模型不可用而停。"""
    return (not r.get("a") and not r.get("b") and r.get("rules_next") == "investigate") or \
        (r.get("b") or {}).get("stop_reason") == "planner_unavailable"


# ---------- 主程序 ----------

def main():
    global REUSE_A, TRUTH
    if ARGS.truth:
        TRUTH = load_truth(ARGS.truth)
    if ARGS.offline:
        investigator.investigate = offline_a
        agent_b.PLANNER = offline_b
    if ARGS.reuse_a:
        REUSE_A = {}
        for line in Path(ARGS.reuse_a).read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if "error" not in r and not needs_redo(r):
                    REUSE_A[r["case_id"]] = r
        investigator.investigate = offline_a  # A 不调模型
    agent_b.SYNC = True
    OUT.mkdir(parents=True, exist_ok=True)
    if ARGS.report_only:
        rows = {}
        for line in (OUT / "results.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                rows[r["case_id"]] = r
        if TRUTH:
            rows = {k: {**r, "truth": reviewed(r["truth"], TRUTH[k])} for k, r in rows.items() if k in TRUTH}
        good = [r for r in rows.values() if "error" not in r and not needs_redo(r)]
        (OUT / "report.md").write_text(summarize(good), encoding="utf-8")
        print(f"已完成 {len(good)} 条，报告：{OUT / 'report.md'}")
        return
    cases = load_cases(Path(ARGS.data))
    if ARGS.ids:
        want = set(ARGS.ids.split(","))
        cases = [c for c in cases if c["case_id"] in want]
    if TRUTH:
        cases = [{**c, "truth": reviewed(c.get("truth") or {}, TRUTH[c["case_id"]])} for c in cases if c["case_id"] in TRUTH]
    cases = pick(cases, ARGS.limit, ARGS.seed)
    if REUSE_A is not None:
        cases = [c for c in cases if c["case_id"] in REUSE_A]  # 只跑旧结果里有 A 的案件
    res_path = OUT / "results.jsonl"
    done = {}
    if ARGS.resume and res_path.exists():
        for line in res_path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if "error" not in r and not needs_redo(r):
                done[r["case_id"]] = r
    todo = [c for c in cases if c["case_id"] not in done]
    print(f"共 {len(cases)} 条，待跑 {len(todo)} 条，输出 {OUT}", flush=True)
    rows = list(done.values())
    t0 = time.time()
    with open(res_path, "a" if ARGS.resume else "w", encoding="utf-8") as fh, ThreadPoolExecutor(max(1, ARGS.workers)) as ex:
        futs = {ex.submit(run_one, c): c for c in todo}
        for i, f in enumerate(as_completed(futs), 1):
            r = f.result()
            rows.append(r)
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            fh.flush()
            a, b = (r.get("a") or {}).get("decision", "-"), (r.get("b") or {}).get("decision", "-")
            print(f"[{i}/{len(todo)}] {r['case_id']} 标准 {r['truth'].get('decision')} | 去向 {r.get('outcome', 'ERR')} | A {a} | B {b} | "
                  f"{r['seconds']}s {('错误 ' + r['error']) if r.get('error') else ''}", flush=True)
    if ARGS.resume:  # 续跑时同一案件可能有旧的出错记录，只留最新
        rows = list({r["case_id"]: r for r in rows}.values())
    rows = [r for r in rows if not needs_redo(r)] + [r for r in rows if needs_redo(r) and "error" in r]
    (OUT / "report.md").write_text(summarize(rows), encoding="utf-8")
    bad = sum(1 for r in rows if r.get("error"))
    print(f"完成，用时 {time.time() - t0:.0f} 秒，出错 {bad} 条。报告：{OUT / 'report.md'}")


if __name__ == "__main__":
    main()

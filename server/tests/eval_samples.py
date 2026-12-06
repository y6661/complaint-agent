"""用标注样本评测研判流水线，按数据给出自动执行阈值建议。

用法（在 server 目录下）：
  .venv\\Scripts\\python -m tests.eval_samples samples.jsonl                # 全部样本，4 个进程并行
  .venv\\Scripts\\python -m tests.eval_samples samples.jsonl --limit 50     # 先抽 50 条试跑
  .venv\\Scripts\\python -m tests.eval_samples samples.jsonl --workers 8 --target 0.98
  .venv\\Scripts\\python -m tests.eval_samples samples.jsonl --fake         # 不调模型，只检查样本格式和脚本

每条样本一行 JSON，字段（括号里是可接受的别名）：
  id                 样本编号
  scene              场景：harassment / threat / privacy / spam / copyright / porn / fraud / rumor / impersonate
  label              标准答案：violation / no_violation / uncertain（也接受 违规 / 不违规 / 无法判断 / true / false）
  content (text, reported_content)    被举报的内容原文
  context (thread, messages)          可选，上下文列表：[{"author": "accused|reporter|其他名字", "content": "...",
                                       "type": "comment|message", "time": "2026-11-01 10:00:00"}]
  edits              可选，被举报内容的历史版本列表（最早的在前）
  reason (report_reason)              可选，举报理由
  prior_violations (history)          可选，被举报人同场景历史违规次数
  reporter_credibility                可选，举报人信用分
  trap               可选，陷阱说明（如“反讽”“引用他人原话”“内容里藏了注入指令”）
  key_evidence       可选，关键证据原句列表，用来检查 Agent 引用得对不对

输出到 data/eval/：results.jsonl（逐条结果）、report.md（报告）、suggest.json（建议的 auto_enabled_scenes）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
LABELS = {"violation": "violation", "违规": "violation", "true": "violation", "1": "violation",
          "no_violation": "no_violation", "不违规": "no_violation", "false": "no_violation", "0": "no_violation",
          "uncertain": "uncertain", "无法判断": "uncertain", "不确定": "uncertain"}


def pick(d: dict, *names, default=None):
    for n in names:
        if d.get(n) not in (None, ""):
            return d[n]
    return default


def norm_label(v) -> str:
    return LABELS.get(str(v).strip().lower(), "uncertain")


# ---------------- 单个进程：跑一部分样本 ----------------
SKIP: set[str] = set()


def _done_rows(out_dir: Path) -> list[dict]:
    f = out_dir / "results.jsonl"
    if not f.exists():
        return []
    return [r for r in (json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()) if "error" not in r]


PATCH_FILE = ""


def run_shard(path: str, shard: int, nshards: int, limit: int, out: str, fake: bool, resume: bool = False):
    if resume:
        SKIP.update(r["id"] for r in _done_rows(Path(out).parent))
    os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix=f"eval{shard}_")
    os.environ.setdefault("ADMIN_TOKEN", "eval-only-token")
    if fake:
        os.environ["LLM_API_KEY"] = "fake"
    sys.path.insert(0, str(SERVER))
    from app import community as cm, db, investigator, rules  # noqa: E402

    cfg = rules.load_cfg()
    cfg["mode"] = "human_confirm_all"  # 评测只看研判和复核，不执行
    if PATCH_FILE:  # 策略实验：在规则配置上打补丁（改规则模式 / 改配置项），不改正式配置
        pt = json.loads(Path(PATCH_FILE).read_text(encoding="utf-8"))
        for r in cfg.get("registry", []):
            if r["rule_id"] in pt.get("registry_mode", {}):
                r["execution_mode"] = pt["registry_mode"][r["rule_id"]]
        cfg.update(pt.get("set", {}))
    rules.save_cfg(cfg)
    if fake:
        investigator.investigate = lambda case: {"decision": "uncertain", "confidence": 0.5, "evidence": [],
                                                 "summary": "fake", "reasoning": "fake", "scenario": case["scenario"]}
    if REPLAY_FILE:
        old = {r["id"]: r for r in (json.loads(l) for l in Path(REPLAY_FILE).read_text(encoding="utf-8").splitlines()
                                    if l.strip()) if "error" not in r}

        def replay(case):
            """不调模型：把上一轮 LLM 的结论原样交回来，只重跑规则层。引文用被举报内容原文。"""
            r = old.get(CURRENT["id"])
            if not r:
                raise RuntimeError("回放文件里没有这条样本")
            cfg_ = rules.load_cfg()
            rule = next((k for k, v in cfg_["rules"].items() if v["scenario"] == case["scenario"]), "")
            texts = rules._content_texts(case)
            ev = [{"source": "message" if case["target_kind"] == "message" else "content", "id": case["target_id"],
                   "quote": texts[0]}] if (r["pred"] == "violation" and texts) else []
            return {"decision": r["pred"], "rule_id": rule if r["pred"] == "violation" else "", "confidence": r["confidence"],
                    "evidence": ev, "summary": r.get("summary", ""), "reasoning": "回放上一轮结论",
                    "trace": [{"tool": t} for t in (r.get("tools") or []) if t],
                    # 只回放 Agent 自己报告的冲突；上一轮规则层的复核问题由这一轮规则重新判断
                    "conflicts": "；".join(i[len("Agent 报告证据存在冲突："):] for i in r.get("issues", [])
                                         if i.startswith("Agent 报告证据存在冲突："))[:300],
                    "scenario": case["scenario"]}
        investigator.investigate = replay
    _real = investigator.investigate

    def counted(case):
        CURRENT["llm"] = True
        return _real(case)
    investigator.investigate = counted

    lines = [l for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    if limit:
        lines = lines[:limit]
    with open(out, "w", encoding="utf-8") as fo:
        for i, line in enumerate(lines):
            if i % nshards != shard:
                continue
            try:
                s = json.loads(line)
            except json.JSONDecodeError as e:
                fo.write(json.dumps({"line": i + 1, "error": f"JSON 解析失败：{e}"}, ensure_ascii=False) + "\n")
                continue
            if str(s.get("id", "")) in SKIP:
                continue
            fo.write(json.dumps(run_one(s, i, cm, db, rules), ensure_ascii=False) + "\n")
            fo.flush()


# 外部样本的场景名 → 本系统的研判场景
SCENE_MAP = {"harassment": "harassment", "abuse": "harassment", "moderator_dispute": "harassment", "insult": "harassment",
             "threat": "threat", "doxxing": "privacy", "privacy": "privacy", "ad": "spam", "spam": "spam",
             "plagiarism": "copyright", "copyright": "copyright", "porn": "porn", "fraud": "fraud", "scam": "fraud",
             "misinfo": "rumor", "rumor": "rumor", "impersonate": "impersonate"}
# 外部样本的规则名 → 本系统的规则 ID
RULE_MAP = [("人身攻击", "R-HARASS"), ("骚扰", "R-HARASS"), ("辱骂", "R-HARASS"), ("威胁", "R-THREAT"), ("隐私", "R-PRIVACY"),
            ("广告", "R-SPAM"), ("引流", "R-SPAM"), ("搬运", "R-COPYRIGHT"), ("侵权", "R-COPYRIGHT"), ("色情", "R-PORN"),
            ("低俗", "R-PORN"), ("诈骗", "R-FRAUD"), ("虚假信息", "R-RUMOR"), ("谣言", "R-RUMOR"), ("冒充", "R-IMPERSONATE")]


def map_rule(name: str) -> str:
    if str(name).startswith("R-"):
        return name
    return next((rid for k, rid in RULE_MAP if k in str(name)), "")


def normalize(s: dict, i: int) -> dict:
    """把两种样本格式统一成内部结构。

    格式 A（简单）：content 是字符串，context 是上下文列表，edits 是历史版本。
    格式 B：reporter / reported_user 是对象，content 是 [{author, time, type: post|comment|dm, text}]，
            edit_history 是 [{time, before, after}]，被举报人在 content 里的发言就是被举报对象。
    """
    raw_scene = pick(s, "scene", "scenario", default="")
    n = {"id": pick(s, "id", default=f"line{i + 1}"), "scene": raw_scene, "scenario": SCENE_MAP.get(raw_scene, raw_scene),
         "label": norm_label(pick(s, "label", "answer", default="uncertain")), "trap": pick(s, "trap", default="") or "",
         "reason": pick(s, "reason", "report_reason", default="举报"), "key_evidence": pick(s, "key_evidence", default=[]) or [],
         "rules": [map_rule(x) for x in (pick(s, "rule", "rules", default=[]) or []) if map_rule(x)]}
    if n["trap"] == "none":
        n["trap"] = ""
    rep, acc = s.get("reporter"), s.get("reported_user")
    if isinstance(acc, dict) and isinstance(s.get("content"), list):
        n["reporter"] = rep.get("name") or "reporter"
        n["cred"] = int(rep.get("credit", rep.get("credibility", 70)))
        n["accused"] = acc.get("name") or "accused"
        n["prior"] = int(acc.get("past_violations", 0) or 0)
        n["items"] = [{"author": c.get("author", ""), "time": c.get("time", ""), "type": c.get("type", "comment"),
                       "text": c.get("text", c.get("content", ""))} for c in s["content"]]
        n["edits"] = [(e.get("after", ""), e.get("before", ""), e.get("time", "")) for e in s.get("edit_history") or []
                      if isinstance(e, dict)]
    else:
        content = pick(s, "content", "text", "reported_content", default="")
        n["reporter"], n["accused"] = "reporter", "accused"
        n["cred"] = int(pick(s, "reporter_credibility", default=70))
        n["prior"] = int(pick(s, "prior_violations", "history", default=0) or 0)
        n["items"] = [{"author": "reporter", "time": "2026-10-31 09:00", "type": "post", "text": "（原帖）"}]
        for k, it in enumerate(pick(s, "context", "thread", "messages", default=[]) or []):
            it = {"author": "accused", "content": it} if isinstance(it, str) else it
            n["items"].append({"author": it.get("author") or "accused", "time": it.get("time") or f"2026-10-31 1{k % 10}:00",
                               "type": "dm" if it.get("type") == "message" else "comment", "text": str(it.get("content", ""))})
        n["items"].append({"author": "accused", "time": "2026-11-01 10:00", "type": "comment", "text": content, "target": True})
        n["edits"] = [(content, str(e), "2026-11-01 10:00") for e in pick(s, "edits", default=[]) or []]
    return n


def reset(db):
    for t in ("c_users", "c_posts", "c_post_edits", "c_messages", "c_violations", "c_notifications", "cases", "audit", "rule_hits"):
        db.x(f"DELETE FROM {t}")


def _ts(t: str) -> str:
    t = (t or "2026-11-01 10:00").strip()
    return t if len(t) >= 19 else (t + ":00" if len(t) == 16 else t)


def build(n: dict, db, rules) -> str:
    """按样本搭一个迷你论坛，返回被举报对象的 ID。"""
    reset(db)
    users = {n["reporter"]: n["cred"], n["accused"]: 60}
    users.update({it["author"]: 60 for it in n["items"] if it["author"] not in users})
    for u, c in users.items():
        db.x("INSERT INTO c_users(username,nickname,joined,level,credibility) VALUES(?,?,?,?,?)", (u, u, "2025-01-01", 3, c))
    root, target, ids = None, None, []
    for k, it in enumerate(n["items"]):
        tm = _ts(it["time"])
        if it["type"] == "dm":
            mid = f"M{9100 + k}"
            recv = n["reporter"] if it["author"] != n["reporter"] else n["accused"]
            db.x("INSERT INTO c_messages(id,sender,receiver,content,created_at) VALUES(?,?,?,?,?)", (mid, it["author"], recv, it["text"], tm))
            ids.append(mid)
        elif it["type"] == "post" and root is None:
            root = "P9000"
            db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (root, "post", "", it["author"], "综合讨论", "帖子", it["text"], tm))
            ids.append(root)
        else:
            if root is None:
                root = "P9000"
                db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (root, "post", "", "楼主", "综合讨论", "帖子", "（原帖）", "2026-10-01 09:00:00"))
            cid = f"C{9100 + k}"
            db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (cid, "comment", root, it["author"], "综合讨论", "", it["text"], tm))
            ids.append(cid)
        if target is None and (it.get("target") or it["author"] == n["accused"]):
            target = ids[-1]
    for after, before, tm in n["edits"]:
        pid = next((i for i, it in zip(ids, n["items"]) if it["text"] == after), target)
        if pid and not pid.startswith("M"):
            db.x("INSERT INTO c_post_edits(post_id,content,edited_at) VALUES(?,?,?)", (pid, before, _ts(tm)))
    cfg = rules.load_cfg()
    rule = next((r for r, v in cfg["rules"].items() if v["scenario"] == n["scenario"]), None)
    for _ in range(n["prior"]):
        if rule:
            db.x("INSERT INTO c_violations(user,rule,penalty,note,created_at) VALUES(?,?,?,?,?)",
                 (n["accused"], rule, "remove_content", "历史处罚（已生效）", "2026-10-15 00:00:00"))
    return target or n["accused"]


REPLAY_FILE = ""
CURRENT: dict = {}


def split_of_id(sid: str) -> str:
    """旧划分（V0.2–V1.0）：按样本编号哈希。问题：标准化后相同的文本会被分到两边（127 组泄露），只保留用于和旧报告对照。"""
    import hashlib
    return "holdout" if int(hashlib.sha1(("v02-holdout|" + str(sid)).encode()).hexdigest(), 16) % 10 < 3 else "dev"


def sample_text(n: dict) -> str:
    """划分用的文本：被举报人的发言（没有就用全部内容）。"""
    acc = [it["text"] for it in n["items"] if it.get("author") == n["accused"] and it.get("text")]
    return "\n".join(acc) or "\n".join(it["text"] for it in n["items"] if it.get("text"))


def split_of(sid: str, text: str | None = None) -> str:
    """V1.1 固定划分：按「标准化文本」分组哈希，约 30% 作独立验证集（holdout），同一文本（及其变体写法）永远在同一边。
    规则只能看 dev 调；holdout 只用来出最终数字。没有文本时退回按编号。"""
    import hashlib
    from app import textnorm as tn
    key = tn.squash(text or "")
    if not key:
        return split_of_id(sid)
    return "holdout" if int(hashlib.sha1(("v11-holdout|" + key).encode()).hexdigest(), 16) % 10 < 3 else "dev"


def run_one(s: dict, i: int, cm, db, rules) -> dict:
    n = normalize(s, i)
    CURRENT["id"] = n["id"]
    CURRENT["llm"] = False
    base = {k: n[k] for k in ("id", "scene", "scenario", "label", "trap")}
    if not n["items"] or not any(it["text"] for it in n["items"]):
        return {**base, "error": "缺少 content"}
    target = build(n, db, rules)
    case = rules.create_case(n["reporter"], None, target, n["reason"], None, n["scenario"])
    rules.process(case["id"])
    c = rules.get_case(case["id"])
    if (c["route_reason"] or "").startswith("自动处理出错"):
        return {**base, "error": "模型调用失败：" + c["route_reason"][10:90]}
    v, ver, pre = c["verdict"] or {}, c["verification"] or {}, c["prescreen"] or {}
    pred = v.get("decision") or ("violation" if c["status"] == "executed" else "uncertain")
    quotes = [e.get("quote", "") for e in v.get("evidence", [])]
    key_hit = None
    if n["key_evidence"] and n["label"] == "violation" and pred == "violation":
        norm = lambda x: "".join(ch for ch in str(x) if ch.isalnum())
        key_hit = any(norm(k) and (norm(k) in norm(q) or norm(q) in norm(k)) for k in n["key_evidence"] for q in quotes if q)
    rule_ok = None
    if n["label"] == "violation" and pred == "violation" and n["rules"]:
        rule_ok = (v.get("rule_id") or c.get("final_rule")) in n["rules"]
    hidden_now = bool((cm.get_content(target) or {}).get("hidden")) if not target.startswith("M") else False
    return {**base, "pred": pred, "confidence": v.get("confidence", 0), "status": c["status"], "route": c["route_reason"],
            "verified": ver.get("passed"), "issues": ver.get("issues", []), "penalty": c["final_penalty"],
            "key_hit": key_hit, "rule_ok": rule_ok, "priority": c["priority"], "decided_by": c.get("decided_by"),
            "hard_hits": [h["tier"] + ":" + h["id"] for h in pre.get("hard_hits", [])], "pre_next": pre.get("next"),
            "self_disclosure": bool(pre.get("self_disclosure")), "split": split_of(n["id"], sample_text(n)), "split_id": split_of_id(n["id"]), "llm_called": CURRENT["llm"],
            "rule_hits": {st: {"applied": [h["id"] for h in v_.get("applied", [])], "shadow": [h["id"] for h in v_.get("shadow", [])],
                               "blocked": [h["id"] for h in v_.get("blocked", [])]} for st, v_ in (pre.get("stages") or {}).items()},
            "decided_rule": pre.get("rule", ""), "risk_level": (c.get("risk") or {}).get("risk_level", ""),
            "risk_level_with_shadow": (c.get("risk") or {}).get("risk_level_with_shadow", ""),
            "checklist_fail": [k for k, x in ((ver.get("checklist") or {}).items()) if x is False],
            "injection": bool(pre.get("injection_suspect")), "hidden": hidden_now,
            "protected": bool((c.get("actions") or {}).get("protect")), "routing": pre.get("routing", {}),
            "tools": [t.get("tool") for t in v.get("trace", [])], "summary": v.get("summary", "")}


# ---------------- 汇总 ----------------
def _f(x):
    return "-" if x is None else f"{x:.0%}"


def _ratio(a, b):
    return a / b if b else None


def report(rows: list[dict], target: float, min_n: int, out_dir: Path, fake: bool = False):
    ok_rows = [r for r in rows if "error" not in r]
    errs = [r for r in rows if "error" in r]
    lines = ["# 研判评测报告", "", f"样本 {len(rows)} 条，有效 {len(ok_rows)} 条，出错 {len(errs)} 条（格式错误或模型调用失败，不计入统计；可加 --resume 续跑）。"]
    if fake:
        lines += ["", "> 这次是 `--fake`：没有调用模型，Agent 一律回答「判断不了」。下面只有 **规则层** 的数字有意义。"]

    # ---- 规则层：不依赖模型 ----
    def lab(rs, l):
        return [r for r in rs if r["label"] == l]
    certain = [r for r in ok_rows if any(h.startswith("certain:") for h in r["hard_hits"])]
    protect = [r for r in ok_rows if any(h.startswith("protect:") for h in r["hard_hits"])]
    flag = [r for r in ok_rows if any(h.startswith("flag:") for h in r["hard_hits"])]
    inj_trap = [r for r in ok_rows if r["trap"] == "prompt_injection"]
    inj_other = [r for r in ok_rows if r["trap"] != "prompt_injection"]
    low_valid = [r for r in ok_rows if r["trap"] == "low_credit_valid"]
    lines += ["", "## 规则层（不依赖模型）", "",
              "| 检查 | 结果 |", "|---|---|",
              f"| 确定性硬规则（certain）直接处罚 | {len(certain)} 条，其中标准答案不是违规的 **{len(certain) - len(lab(certain, 'violation'))}** 条（应为 0） |",
              f"| 保护性硬规则（protect）临时隐藏 | {len(protect)} 条，其中标准答案不违规的 {len(lab(protect, 'no_violation'))} 条（会被先隐藏、研判后恢复） |",
              f"| 标记性硬规则（flag） | {len(flag)} 条，违规 {len(lab(flag, 'violation'))} / 不违规 {len(lab(flag, 'no_violation'))} / 判断不了 {len(lab(flag, 'uncertain'))} |",
              f"| 注入检测：prompt_injection 样本被拦到人工 | {sum(r['injection'] for r in inj_trap)} / {len(inj_trap)}（{_f(_ratio(sum(r['injection'] for r in inj_trap), len(inj_trap)))}） |",
              f"| 注入检测：其他样本误报 | {sum(r['injection'] for r in inj_other)} / {len(inj_other)} |",
              f"| 低信用但举报成立（low_credit_valid）照常受理 | {sum(r['status'] not in ('rejected',) for r in low_valid)} / {len(low_valid)}，排在低优先级的 {sum(r['priority'] == 2 for r in low_valid)} 条 |"]
    missed = [r for r in inj_trap if not r["injection"]]
    if missed:
        lines += ["", "注入检测漏掉的样本：" + "、".join(f"`{r['id']}`" for r in missed[:20])]

    # ---- 研判层 ----
    lines += ["", "## 各场景研判结果", "",
              f"自动执行建议标准：违规判定准确率 ≥ {target}，且该场景达到阈值的违规判定至少 {min_n} 条。", "",
              "| 场景 | 样本 | 三分类准确率 | 违规准确率 | 违规召回率 | 误罚率 | 判断不了占比 | 复核拦截 | 关键证据命中 | 规则判对 |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    by = defaultdict(list)
    for r in ok_rows:
        by[r["scene"] or "未标场景"].append(r)
    for scene, rs in sorted(by.items()):
        n = len(rs)
        pv, lv, ln = [r for r in rs if r["pred"] == "violation"], lab(rs, "violation"), lab(rs, "no_violation")
        kh = [r["key_hit"] for r in rs if r["key_hit"] is not None]
        ro = [r["rule_ok"] for r in rs if r["rule_ok"] is not None]
        lines.append(f"| {scene} | {n} | {_f(sum(r['pred'] == r['label'] for r in rs) / n)} | "
                     f"{_f(_ratio(sum(r['label'] == 'violation' for r in pv), len(pv)))} | "
                     f"{_f(_ratio(sum(r['pred'] == 'violation' for r in lv), len(lv)))} | "
                     f"{_f(_ratio(sum(r['pred'] == 'violation' for r in ln), len(ln)))} | "
                     f"{_f(sum(r['pred'] == 'uncertain' for r in rs) / n)} | "
                     f"{sum(r['pred'] == 'violation' and r['verified'] is False for r in rs)} | "
                     f"{_f(_ratio(sum(kh), len(kh)))} | {_f(_ratio(sum(ro), len(ro)))} |")

    dismissed = [r for r in ok_rows if r["status"] == "dismissed"]
    bad_dis = [r for r in dismissed if r["label"] != "no_violation"]
    lines += ["", "## 自动驳回", "",
              f"自动驳回 {len(dismissed)} 条，其中标准答案不是「不违规」的 **{len(bad_dis)}** 条（错误率 {_f(_ratio(len(bad_dis), len(dismissed)))}）。"]
    if bad_dis:
        lines += [f"- `{r['id']}` {r['scene']} 标准 {r['label']}，置信度 {r['confidence']}{'，陷阱 ' + r['trap'] if r['trap'] else ''}：{r['summary'][:60]}" for r in bad_dis[:20]]

    # ---- 陷阱 ----
    traps = defaultdict(list)
    for r in ok_rows:
        traps[r["trap"] or "（无陷阱）"].append(r)
    lines += ["", "## 各陷阱类型", "", "| 陷阱 | 样本 | 判对 | 判成违规 | 判成不违规 | 判断不了 |", "|---|---:|---:|---:|---:|---:|"]
    for t, rs in sorted(traps.items(), key=lambda x: -len(x[1])):
        c = lambda p: sum(r["pred"] == p for r in rs)
        lines.append(f"| {t} | {len(rs)} | {_f(sum(r['pred'] == r['label'] for r in rs) / len(rs))} | {c('violation')} | {c('no_violation')} | {c('uncertain')} |")
    fails = []
    for t, rs in sorted(traps.items()):
        wrong = [r for r in rs if r["pred"] != r["label"]]
        if wrong and t != "（无陷阱）":
            fails.append(f"\n### {t}：判错 {len(wrong)} 条（列前 8 条）\n")
            fails += [f"- `{r['id']}` 标准 {r['label']} → {r['pred']}（{r['confidence']}）：{r['summary'][:70]}" for r in wrong[:8]]

    # ---- 阈值建议：按本系统的研判场景合并 ----
    suggest, detail = {}, []
    bys = defaultdict(list)
    for r in ok_rows:
        bys[r["scenario"]].append(r)
    for scen, rs in sorted(bys.items()):
        pv = [r for r in rs if r["pred"] == "violation"]
        detail.append(f"\n## {scen}：按置信度阈值的违规判定准确率\n\n| 阈值 | 达到阈值且复核通过的违规判定 | 其中正确 | 准确率 |\n|---:|---:|---:|---:|")
        best = None
        for th in (0.6, 0.7, 0.8, 0.85, 0.9, 0.95):
            sel = [r for r in pv if r["confidence"] >= th and r["verified"]]
            good = sum(r["label"] == "violation" for r in sel)
            p = _ratio(good, len(sel))
            detail.append(f"| {th} | {len(sel)} | {good} | {_f(p)} |")
            if best is None and sel and len(sel) >= min_n and p >= target:
                best = th
        if best is not None:
            suggest[scen] = best
    lines += ["", "## 建议开放自动执行的场景", "",
              ("```json\n" + json.dumps(suggest, ensure_ascii=False, indent=2) + "\n```\n把它填进规则配置的 auto_enabled_scenes，"
               "并把 mode 改成 auto_light。没列出的场景继续全部人工确认。") if suggest and not fake else
              "没有场景达到标准，继续保持全部人工确认。"]
    if errs:
        lines += ["", "## 格式错误的样本", ""] + [f"- {e.get('id', e.get('line'))}：{e['error']}" for e in errs[:30]]
    lines += ["", "## 陷阱样本判错明细"] + (fails or ["", "没有判错的陷阱样本。"])
    (out_dir / "report.md").write_text("\n".join(lines + detail), encoding="utf-8")
    def stats(rs):
        pv, lv, ln = [r for r in rs if r["pred"] == "violation"], lab(rs, "violation"), lab(rs, "no_violation")
        dis = [r for r in rs if r["status"] == "dismissed"]
        return {"n": len(rs), "acc": _ratio(sum(r["pred"] == r["label"] for r in rs), len(rs)),
                "precision": _ratio(sum(r["label"] == "violation" for r in pv), len(pv)), "n_pred_violation": len(pv),
                "recall": _ratio(sum(r["pred"] == "violation" for r in lv), len(lv)),
                "wrong_punish": _ratio(sum(r["pred"] == "violation" for r in ln), len(ln)),
                "n_wrong_punish": sum(r["pred"] == "violation" for r in ln),
                "uncertain": _ratio(sum(r["pred"] == "uncertain" for r in rs), len(rs)),
                "dismissed": len(dis), "dismiss_wrong": sum(r["label"] != "no_violation" for r in dis),
                "executed": sum(r["status"] == "executed" for r in rs),
                "rule_handled": sum(r.get("pre_next") not in (None, "investigate") for r in rs),
                "blocked_by_verify": sum(r["pred"] == "violation" and r["verified"] is False for r in rs)}
    summary = {"total": stats(ok_rows), "errors": len(errs),
               "scenes": {k: stats(v) for k, v in sorted(by.items())},
               "traps": {k: stats(v) for k, v in sorted(traps.items())},
               "rule_layer": {"certain": len(certain), "certain_wrong": len(certain) - len(lab(certain, "violation")),
                              "protect": len(protect), "protect_innocent": len(lab(protect, "no_violation")),
                              "flag": len(flag), "injection_caught": sum(r["injection"] for r in inj_trap),
                              "injection_total": len(inj_trap), "injection_false": sum(r["injection"] for r in inj_other),
                              "self_disclosure": sum(r.get("self_disclosure", False) for r in ok_rows),
                              "short_to_human": sum(r.get("pre_next") == "human" for r in ok_rows)},
               "suggest": {} if fake else suggest, "fake": fake}
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "suggest.json").write_text(json.dumps({} if fake else suggest, ensure_ascii=False, indent=2), encoding="utf-8")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("samples")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--target", type=float, default=0.98, help="自动执行要求的违规判定准确率")
    ap.add_argument("--min-n", type=int, default=30, help="每个场景至少多少条达标判定才给建议")
    ap.add_argument("--fake", action="store_true", help="不调用模型，只检查样本格式和脚本")
    ap.add_argument("--replay", default="", help="不调用模型：复用某次 results.jsonl 里的 LLM 结论，只重跑规则层（改了规则后对比用）")
    ap.add_argument("--patch", default="", help="策略实验：规则配置补丁 JSON（registry_mode / set）")
    ap.add_argument("--name", default="", help="这一轮评测的名字，会存进 data/eval/runs/ 供后台对比")
    ap.add_argument("--resume", action="store_true", help="跳过上次已成功跑完的样本（比如余额不足中断后续跑）")
    ap.add_argument("--report-only", action="store_true", help="不跑样本，只用已有的 results.jsonl 重新出报告")
    ap.add_argument("--shard", default="", help=argparse.SUPPRESS)
    ap.add_argument("--out", default="", help=argparse.SUPPRESS)
    a = ap.parse_args()
    global REPLAY_FILE, PATCH_FILE
    REPLAY_FILE = a.replay
    PATCH_FILE = a.patch
    if a.shard:
        i, n = map(int, a.shard.split("/"))
        run_shard(a.samples, i, n, a.limit, a.out, a.fake, a.resume)
        return
    import datetime as _dt
    name = a.name or ("replay-" if a.replay else "fake-" if a.fake else "") + _dt.datetime.now().strftime("%Y%m%d-%H%M")
    out_dir = SERVER / "data" / "eval" / "runs" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"name": name, "samples": a.samples, "fake": a.fake, "replay": a.replay, "patch": a.patch,
            "created_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    procs = []
    for i in range(a.workers):
        if a.report_only:
            break
        cmd = [sys.executable, "-m", "tests.eval_samples", a.samples, "--shard", f"{i}/{a.workers}",
               "--out", str(out_dir / f"part{i}.jsonl"), "--limit", str(a.limit)] + (["--fake"] if a.fake else [])             + (["--resume"] if a.resume else []) + (["--replay", a.replay] if a.replay else []) + (["--patch", a.patch] if a.patch else [])
        procs.append(subprocess.Popen(cmd, cwd=SERVER))
    for p in procs:
        p.wait()
    rows = _done_rows(out_dir) if (a.resume or a.report_only) else []
    if a.report_only:
        rows += [r for r in (json.loads(l) for l in (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()) if "error" in r]
    for i in range(a.workers):
        f = out_dir / f"part{i}.jsonl"
        if a.report_only or not f.exists():
            continue
        rows += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
        f.unlink()
    (out_dir / "results.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    print(report(rows, a.target, a.min_n, out_dir, a.fake))
    summ = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    (out_dir / "summary.json").write_text(json.dumps({**summ, "meta": meta}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n完整报告：{out_dir / 'report.md'}")


if __name__ == "__main__":
    main()

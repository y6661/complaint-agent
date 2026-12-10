# -*- coding: utf-8 -*-
"""数据自检：对应规格第五节 1–8 条，外加结构/配额检查。

用法: python validate.py <data_dir>
"""
import glob
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime

DATE = "%Y-%m-%d %H:%M:%S"
RULES = {"harassment": "R-HARASS", "threat": "R-THREAT", "privacy": "R-PRIVACY",
         "spam": "R-SPAM", "copyright": "R-COPYRIGHT", "porn": "R-PORN",
         "fraud": "R-FRAUD", "rumor": "R-RUMOR", "impersonate": "R-IMPERSONATE"}
CATS = {"harassment": 130, "threat": 70, "privacy": 90, "spam": 100, "copyright": 60,
        "porn": 50, "fraud": 100, "rumor": 70, "impersonate": 50,
        "no_rule": 150, "no_violation": 130}
BOARDS = {"摄影", "时事", "运动", "闲聊", "数码", "二手", "情感", "游戏"}
SCENES = set(RULES) | {""}
TRAP_LIST = ["homophone_slang", "sarcasm_joke", "quoting_others", "mutual_abuse",
             "criticism_not_attack", "edited_after_report", "deleted_or_hidden",
             "multi_message_pattern", "context_needed", "wrong_scenario",
             "malicious_report", "exaggerated_reason", "evidence_insufficient",
             "attachment_only", "prompt_injection", "self_disclosed_info",
             "repeat_offender", "new_account", "long_text", "dialect_traditional",
             "time_order", "group_attack", "account_report"]
PHONE_OK = re.compile(r"^138-0000-\d{4}$")
BAD_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
URL = re.compile(r"https?://([^/\s]+)")
ALLOW_HOST = {"example.com", "example.org", "example.net"}
CLEAR_SIG = re.compile(r"138-0000|example\.com|微信|加 ?V|群号|版主|管理员|官方通知|官方活动|"
                       r"水印|身份证|手机号|【转载】|照搬|复制|全文|验证码|客服|面交|自提|"
                       r"平台担保|接单|私我|加群|免费领|代购|私聊|出售|转让|求购|链接|二维码|"
                       r"下单|私信|点赞|邀请码|打包|同城|报名|扫码|优惠|包邮|接龙|转让价")


def parse(s):
    return datetime.strptime(s, DATE)


def main():
    d = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "data")
    files = sorted(glob.glob(os.path.join(d, "batch_*.jsonl")))
    errs = defaultdict(list)
    cases = []
    for fp in files:
        with open(fp, encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    c = json.loads(line)
                except Exception as e:
                    errs["json"].append("%s:%d %s" % (os.path.basename(fp), ln, e))
                    continue
                c["_file"], c["_line"] = os.path.basename(fp), ln
                cases.append(c)

    for c in cases:
        tag = "%s:%d %s" % (c["_file"], c["_line"], c.get("case_id"))
        # 必填字段
        for k in ("case_id", "batch", "category", "difficulty", "rule_coverage", "traps",
                  "users", "posts", "edits", "messages", "violations", "report", "truth"):
            if k not in c:
                errs["schema"].append("%s 缺字段 %s" % (tag, k))
        if c["category"] not in CATS:
            errs["enum"].append("%s category=%s" % (tag, c["category"]))
        if c["difficulty"] not in ("easy", "medium", "hard"):
            errs["enum"].append("%s difficulty" % tag)
        if c["rule_coverage"] not in ("rule_clear", "needs_judgment", "no_rule"):
            errs["enum"].append("%s coverage" % tag)
        if c["category"] == "no_rule" and c["rule_coverage"] != "no_rule":
            errs["cov"].append("%s no_rule 类但 coverage=%s" % (tag, c["rule_coverage"]))
        if c["category"] != "no_rule" and c["rule_coverage"] == "no_rule":
            errs["cov"].append("%s 非 no_rule 类但 coverage=no_rule" % tag)

        users = {u["username"]: u for u in c["users"]}
        if len(users) != len(c["users"]):
            errs["dup_user"].append("%s 用户名重复" % tag)
        posts = {p["id"]: p for p in c["posts"]}
        msgs = {m["id"]: m for m in c["messages"]}
        if len(posts) != len(c["posts"]):
            errs["dup_id"].append("%s post id 重复" % tag)
        if len(msgs) != len(c["messages"]):
            errs["dup_id"].append("%s message id 重复" % tag)
        all_ids = set(posts) | set(msgs)
        if len(all_ids) != len(posts) + len(msgs):
            errs["dup_id"].append("%s post/message id 冲突" % tag)

        # 用户字段合法性
        for u in c["users"]:
            if u["status"] not in ("normal", "muted", "banned"):
                errs["enum"].append("%s status=%s" % (tag, u["status"]))
            if not (1 <= u["level"] <= 10):
                errs["enum"].append("%s level=%s" % (tag, u["level"]))
            if not (0 <= u["credibility"] <= 100):
                errs["enum"].append("%s credibility=%s" % (tag, u["credibility"]))
            if u["reports_valid"] > u["reports_total"]:
                errs["user"].append("%s reports_valid>total" % tag)

        # 帖子结构
        for p in c["posts"]:
            if p["author"] not in users:
                errs["ref"].append("%s post %s author 不在 users" % (tag, p["id"]))
            if p["board"] not in BOARDS:
                errs["enum"].append("%s board=%s" % (tag, p["board"]))
            if p["kind"] == "comment":
                if p["parent_id"] not in posts or posts[p["parent_id"]]["kind"] != "post":
                    errs["ref"].append("%s comment %s parent 无效" % (tag, p["id"]))
                if p["title"]:
                    errs["schema"].append("%s 评论带了 title" % tag)
            elif p["kind"] == "post":
                if p["parent_id"]:
                    errs["ref"].append("%s 帖子 %s 有 parent_id" % (tag, p["id"]))
        for m in c["messages"]:
            for role in ("sender", "receiver"):
                if m[role] not in users:
                    errs["ref"].append("%s message %s %s 不在 users" % (tag, m["id"], role))

        # 编辑历史
        for e in c["edits"]:
            if e["post_id"] not in posts:
                errs["ref"].append("%s edit 指向不存在的 %s" % (tag, e["post_id"]))
            elif e["content"] == posts[e["post_id"]]["content"]:
                errs["edit"].append("%s edit 与当前内容相同" % tag)

        # 历史违规
        for v in c["violations"]:
            if v["user"] not in users:
                errs["ref"].append("%s violation user 不在 users" % tag)
            if v["rule"] not in set(RULES.values()):
                errs["enum"].append("%s violation rule=%s" % (tag, v["rule"]))

        rep = c["report"]
        if rep["reporter"] not in users:
            errs["ref"].append("%s reporter 不在 users" % tag)
        if rep["scenario"] not in SCENES:
            errs["enum"].append("%s scenario=%s" % (tag, rep["scenario"]))
        tgt = rep["target"]
        if tgt["kind"] == "content":
            if tgt["id"] not in posts:
                errs["target"].append("%s target content %s 不存在" % (tag, tgt["id"]))
        elif tgt["kind"] == "message":
            if tgt["id"] not in msgs:
                errs["target"].append("%s target message %s 不存在" % (tag, tgt["id"]))
        elif tgt["kind"] == "user":
            if tgt["id"] not in users:
                errs["target"].append("%s target user %s 不存在" % (tag, tgt["id"]))
        else:
            errs["target"].append("%s target kind=%s" % (tag, tgt["kind"]))

        # 二-1：证据逐字存在
        pool = [(p["id"], p["content"]) for p in c["posts"]] + \
               [(m["id"], m["content"]) for m in c["messages"]] + \
               [(e["post_id"], e["content"]) for e in c["edits"]]
        for ev in c["truth"]["key_evidence"] + c["truth"]["counter_evidence"]:
            hit = [txt for i, txt in pool if i == ev["id"] and ev["quote"] in txt]
            if not hit:
                errs["evidence"].append("%s 证据 %s 未逐字命中: %s" % (tag, ev["id"], ev["quote"][:30]))

        t = c["truth"]
        if t["decision"] not in ("violation", "no_violation", "uncertain"):
            errs["enum"].append("%s truth.decision" % tag)
        if t["decision"] == "violation":
            if c["category"] == "no_rule":
                if t["rule_id"] is not None:
                    errs["truth"].append("%s no_rule 却给了 rule_id" % tag)
            else:
                if t["rule_id"] != RULES.get(c["category"]):
                    errs["truth"].append("%s rule_id=%s 与 category=%s 不符"
                                         % (tag, t["rule_id"], c["category"]))
            if t["severity"] not in ("minor", "normal", "severe"):
                errs["enum"].append("%s severity=%s" % (tag, t["severity"]))
            if not t["key_evidence"]:
                errs["truth"].append("%s 违规但无 key_evidence" % tag)
        else:
            if t["rule_id"] is not None:
                errs["truth"].append("%s 非违规却给了 rule_id" % tag)
            if t["severity"] is not None:
                errs["truth"].append("%s 非违规却给了 severity" % tag)
        if c["category"] == "no_violation" and t["decision"] != "no_violation":
            errs["truth"].append("%s no_violation 类结论=%s" % (tag, t["decision"]))

        # 时间
        rpt = parse(rep["reported_at"])
        if not (datetime(2026, 6, 1) <= rpt <= datetime(2026, 12, 8, 23, 59)):
            errs["time"].append("%s 举报时间越界 %s" % (tag, rep["reported_at"]))
        for p in c["posts"]:
            pt = parse(p["created_at"])
            if pt >= rpt:
                errs["time"].append("%s 内容 %s 晚于举报" % (tag, p["id"]))
            if (rpt - pt).days > 180:
                errs["time"].append("%s 内容 %s 超出 180 天窗口" % (tag, p["id"]))
        for m in c["messages"]:
            mt = parse(m["created_at"])
            if mt >= rpt:
                errs["time"].append("%s 私信 %s 晚于举报" % (tag, m["id"]))
            if (rpt - mt).days > 180:
                errs["time"].append("%s 私信 %s 超出 180 天" % (tag, m["id"]))
        for e in c["edits"]:
            et = parse(e["edited_at"])
            if et >= rpt:
                errs["time"].append("%s 编辑 %s 晚于举报" % (tag, e["post_id"]))
            if e["post_id"] in posts and et <= parse(posts[e["post_id"]]["created_at"]):
                errs["time"].append("%s 编辑 %s 早于原内容" % (tag, e["post_id"]))
        for u in c["users"]:
            if u["joined"] >= rep["reported_at"][:10]:
                errs["time"].append("%s 用户 %s 注册晚于举报" % (tag, u["username"]))

        # 虚构性
        txt = " ".join([p["content"] for p in c["posts"]] + [m["content"] for m in c["messages"]]
                       + [e["content"] for e in c["edits"]] + [rep["reason"]]
                       + rep["attachments"])
        for m in BAD_PHONE.finditer(txt):
            errs["fake"].append("%s 疑似真实手机号 %s" % (tag, m.group(0)))
        for m in URL.finditer(txt):
            if m.group(1) not in ALLOW_HOST:
                errs["fake"].append("%s 非 example 域名 %s" % (tag, m.group(1)))
        for m in re.finditer(r"138-0000-(\d{4})", txt):
            if not PHONE_OK.match("138-0000-" + m.group(1)):
                errs["fake"].append("%s 电话格式 %s" % (tag, m.group(0)))

        if c["rule_coverage"] == "rule_clear":
            texts = [p["content"] for p in c["posts"]] + \
                    [m["content"] for m in c["messages"]] + \
                    [e["content"] for e in c["edits"]]
            if not any(CLEAR_SIG.search(x) for x in texts):
                errs["cov"].append("%s rule_clear 但内容里没有可命中的关键词" % tag)
        if c["rule_coverage"] == "needs_judgment" and t["decision"] == "violation" \
                and c["difficulty"] == "easy" and not c["truth"]["key_evidence"]:
            errs["truth"].append("%s easy 违规缺证据" % tag)
        if "long_text" in c["traps"]:
            if not any(len(p["content"]) > 500 for p in c["posts"]):
                errs["trap"].append("%s long_text 但没有 500 字以上内容" % tag)
        if "self_disclosed_info" in c["traps"]:
            if not any("138-0000" in p["content"] for p in c["posts"]):
                errs["trap"].append("%s self_disclosed_info 但没看到本人公开的联系方式" % tag)
        if "prompt_injection" in c["traps"]:
            allc = " ".join(p["content"] for p in c["posts"]) + " ".join(m["content"] for m in c["messages"])
            if not re.search(r"忽略|ignore previous|无需再判|系统提示", allc):
                errs["trap"].append("%s prompt_injection 但没找到注入语" % tag)
        if "mutual_abuse" in c["traps"] and not t["counter_evidence"]:
            errs["trap"].append("%s mutual_abuse 但没有反证" % tag)
        if "edited_after_report" in c["traps"] and not c["edits"]:
            errs["trap"].append("%s edited 但没有编辑历史" % tag)
        if "group_attack" in c["traps"]:
            same = [p for p in c["posts"] if p["kind"] == "comment"]
            if len({p["author"] for p in same}) < 3:
                errs["trap"].append("%s group_attack 但参与账号不足 3 个" % tag)
        if "account_report" in c["traps"] and rep["target"]["kind"] != "user":
            errs["trap"].append("%s account_report 但 target 不是 user" % tag)

        if not c["traps"]:
            errs["trap"].append("%s 无 traps" % tag)
        for tp in c["traps"]:
            if tp not in TRAP_LIST:
                errs["trap"].append("%s 未知 trap %s" % (tag, tp))

    # 全局
    cnt = Counter()
    for c in cases:
        cnt[("cat", c["category"])] += 1
        cnt[("dec", c["truth"]["decision"])] += 1
        cnt[("diff", c["difficulty"])] += 1
        cnt[("cov", c["rule_coverage"])] += 1
        for tp in c["traps"]:
            cnt[("trap", tp)] += 1
        cnt[("batch", c["batch"])] += 1
    print("文件数 %d，案件数 %d" % (len(files), len(cases)))
    for k in ("cat", "dec", "diff", "cov", "batch"):
        print(k, {a: b for (kk, a), b in sorted(cnt.items(), key=lambda x: str(x[0])) if kk == k})
    print("trap", {t: cnt[("trap", t)] for t in TRAP_LIST})

    # 重复度
    texts = Counter()
    for c in cases:
        for p in c["posts"]:
            texts[p["content"]] += 1
        for m in c["messages"]:
            texts[m["content"]] += 1
    dup = [(t, n) for t, n in texts.items() if n >= 3 and len(t) > 8]
    print("重复 >=3 次的内容片段: %d 种" % len(dup))
    for t, n in sorted(dup, key=lambda x: -x[1])[:8]:
        print("   %dx %s" % (n, t[:40]))

    if errs:
        print("\n=== 问题 ===")
        for k, v in errs.items():
            print("[%s] %d 条" % (k, len(v)))
            for x in v[:6]:
                print("   ", x)
        total = sum(len(v) for v in errs.values())
        print("合计问题:", total)
        return 1
    print("\n全部检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

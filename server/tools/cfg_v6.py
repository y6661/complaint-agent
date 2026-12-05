"""把 rules.default.json 从 version 5 升到 6（V0.4 规则引擎升级）。幂等：重复运行不会重复添加。

改动：
- A005 频繁举报不受理：排除高危场景/高危信号（6.4：限频不能挡住高危举报）
- A008/A009 短内容：「干净」条件增加风险资产命中、实体命中（6.4：短文本不能只看长度）
- 每条规则补 category（12 类之一）
- 新增规则一律影子：资产黑名单、行为突发、跨账号同一联系方式、私信群发、恶意举报、正则示例
- 新配置：asset_ttl_days、auto_daily_cap_per_user、auto_actions_paused、fusion（V0.7 决策矩阵）
"""
import json
from pathlib import Path

P = Path(__file__).resolve().parent.parent / "rules.default.json"
cfg = json.loads(P.read_text(encoding="utf-8"))
reg = {r["rule_id"]: r for r in cfg["registry"]}

CAT = {"A001": "acceptance", "A002": "evidence", "A003": "evidence", "A004": "acceptance", "A005": "reporter",
       "A006": "reporter", "A007": "content", "A008": "content", "A009": "evidence", "A010": "acceptance",
       "D001": "dedupe", "D003": "dedupe", "D004": "dedupe", "D005": "dedupe", "D006": "reporter", "D007": "dedupe",
       "L2-HASH": "asset", "L2-SPAM-V2": "contact", "L2-BLOCKLIST": "asset", "L2-BATCH": "behavior", "L2-BANNED": "account",
       "L2-IMPERSONATE": "account", "R3-FRAUD": "contact", "R3-PRIVACY": "content", "R3-PRIVACY-SELF": "content",
       "R3-THREAT": "content", "R3-SPAM": "contact", "R3-HARASS": "content", "R3-PORN": "content", "R3-COPYRIGHT": "content",
       "R3-IMPERSONATE": "account", "R3-RUMOR": "content", "R3-HISTORY": "account", "R3-NEW-ACCOUNT": "account"}
for rid, c in CAT.items():
    if rid in reg:
        reg[rid]["category"] = c

HIGH = {"any": [{"f": "high_risk", "op": "truthy"}, {"f": "hit_protect", "op": "truthy"}, {"f": "lex_threat", "op": "truthy"},
                {"f": "lex_fraud", "op": "truthy"}, {"f": "n_id", "op": "gte", "v": 1}]}
if reg["A005"]["exclusions"] != HIGH:
    reg["A005"]["exclusions"] = HIGH
    reg["A005"]["rule_version"] += 1


def add_clean(node):
    """在 A008/A009 的「干净」子条件里追加 asset_hits 为空、entities 为空。"""
    s = json.dumps(node, ensure_ascii=False)
    if "asset_hits" in s:
        return False
    for part in node["all"]:
        if isinstance(part, dict) and "all" in part and any(x.get("f") == "has_contact" for x in part["all"] if isinstance(x, dict)):
            part["all"] += [{"f": "asset_hits", "op": "falsy"}, {"f": "entities", "op": "falsy"}]
            return True
    return False


for rid in ("A008", "A009"):
    if add_clean(reg[rid]["conditions"]):
        reg[rid]["rule_version"] += 1


def rule(rid, name, stage, cat, risk, prio, cond, action, excl=None):
    return {"rule_id": rid, "rule_version": 1, "rule_name": name, "rule_type": stage, "category": cat, "risk_category": risk,
            "priority": prio, "conditions": cond, "exclusions": excl or {}, "action": action, "execution_mode": "shadow",
            "effective_time": "", "expiry_time": "", "enabled": True}


NEW = [
    rule("R4-ASSET-BLOCK", "命中高置信黑名单资产（已审核）", "risk", "asset", "fraud", 9,
         {"f": "asset_block", "op": "truthy"}, {"type": "protect", "level": "high"}, {"f": "asset_exempt", "op": "truthy"}),
    rule("R4-BURST", "发帖突发：24h 发帖为 30 天日均 5 倍以上且多版块", "risk", "behavior", "spam", 40,
         {"all": [{"f": "burst_ratio_24h", "op": "gte", "v": 5}, {"f": "boards_24h", "op": "gte", "v": 3},
                  {"f": "posts_24h", "op": "gte", "v": 5}]}, {"type": "flag", "level": "medium", "label": "发帖突发"}),
    rule("R4-ENTITY-SPREAD", "同一联系方式 7 天内被 3 个以上其他账号发布", "risk", "relation", "spam", 41,
         {"all": [{"f": "entity_shared_accounts", "op": "gte", "v": 3}, {"f": "has_contact", "op": "truthy"}]},
         {"type": "flag", "level": "high", "label": "跨账号同一联系方式"}),
    rule("R4-DM-SPRAY", "7 天内私信 20 个以上不同对象且含联系方式", "risk", "behavior", "spam", 42,
         {"all": [{"f": "dm_targets_7d", "op": "gte", "v": 20}, {"f": "has_contact", "op": "truthy"}]},
         {"type": "flag", "level": "medium", "label": "私信群发引流"}),
    rule("R4-DUP-RATE", "24h 内近似重复帖占比 ≥ 60% 且含联系方式", "risk", "behavior", "spam", 43,
         {"all": [{"f": "dup_rate_24h", "op": "gte", "v": 0.6}, {"f": "ext_link_posts_7d", "op": "gte", "v": 3}]},
         {"type": "flag", "level": "medium", "label": "批量重复引流"}),
    rule("A011", "疑似恶意举报：盯住同一人反复举报且有恶意记录", "acceptance", "reporter", "report_abuse", 32,
         {"all": [{"f": "reporter_malicious", "op": "gte", "v": 2}, {"f": "reporter_target_concentration", "op": "gte", "v": 0.8}]},
         {"type": "lower_priority"}, HIGH),
    rule("R4-REGEX-PAY", "收款/转账诱导话术（正则）", "risk", "content", "fraud", 15,
         {"all": [{"f": "norm_text", "op": "regex", "v": "(转账|打款|付定金|先付|扫码付款|垫付).{0,12}(微信|支付宝|银行卡|账户|收款码)"},
                  {"f": "has_contact", "op": "truthy"}]},
         {"type": "flag", "level": "high", "label": "诱导转账"}, {"f": "self_disclosed", "op": "truthy"}),
    rule("R4-NEW-CONTACT-2", "新账号首周发站外联系方式（需前置命中 R3-NEW-ACCOUNT）", "risk", "account", "spam", 52,
         {"f": "acct_age_days", "op": "between", "v": [0, 7]}, {"type": "raise_priority"}),
]
NEW[-1]["requires"] = ["R3-NEW-ACCOUNT"]
for r in NEW:
    if r["rule_id"] not in reg:
        cfg["registry"].append(r)

cfg.setdefault("asset_ttl_days", 180)
cfg.setdefault("auto_daily_cap_per_user", 3)
cfg.setdefault("auto_actions_paused", False)
cfg.setdefault("fusion", {
    "_note": "V0.7 多信号融合决策矩阵：透明的条件 → 路由，不做概率相加。ML/向量信号默认只影子记录（shadow=true）",
    "shadow_signals": True,
    "ml_high": 0.85, "ml_low": 0.15, "vec_high": 0.8,
})
cfg["version"] = max(cfg["version"], 6)
P.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
print("rules.default.json version", cfg["version"], "rules", len(cfg["registry"]))

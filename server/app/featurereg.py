"""特征注册表（V0.3）：每个特征的名字、类型、分组、数据来源、计算逻辑、缺失值处理、版本。

规则、模型、决策矩阵只能引用这里登记过的特征（ruleset.validate 会检查）。
新增特征：在 features.compute 里算出来，再在这里登记一行；版本号改动意味着旧的评测结果不能直接对比。
时间窗口特征一律以「被举报内容的发布时间」为参照点，不使用参照点之后的数据（防止穿越）。
"""
from __future__ import annotations

VERSION = "features-3"

# (名字, 类型, 分组, 来源, 逻辑, 缺失处理, 版本)
_F = [
    # ---- 受理 ----
    ("reason_empty", "bool", "acceptance", "cases.reason", "举报理由去空白后为空", "无缺失", 1),
    ("scenario", "str", "acceptance", "cases.scenario / 内容猜测", "举报场景；理由为空时按内容关键词猜测", "空字符串", 1),
    ("high_risk", "bool", "acceptance", "cfg.high_risk_scenarios", "场景属于高危（开盒/诈骗/威胁等）", "False", 1),
    ("self_report", "bool", "acceptance", "cases.reporter/accused", "举报自己", "False", 1),
    ("has_new_evidence", "bool", "acceptance", "cases.attachments", "举报人附了材料（截图/链接，只作参考）", "False", 1),
    ("target_kind", "str", "acceptance", "cases.target_kind", "content/message/user", "无缺失", 1),
    ("target_exists", "bool", "acceptance", "c_posts/c_messages/c_users", "被举报对象存在（含已删除留存）", "False", 1),
    ("target_deleted", "bool", "acceptance", "c_posts.deleted", "已被作者删除，按留存版本审查", "False", 1),
    ("target_has_text", "bool", "acceptance", "content_versions", "有可审查的文字", "False", 1),
    ("content_version", "int", "content", "content_versions", "版本数（编辑过 >1）", "0", 1),
    ("content_hash", "str", "dedupe", "当前版本文本", "保守哈希：NFKC+去零宽+压空白+小写，保留标点（避免把不同语义合并）", "空字符串", 2),
    ("text_len", "int", "content", "全部版本", "最长版本的有效字数", "0", 1),
    ("ctx_accused_len", "int", "context", "同帖/私信", "被举报人在上下文里其他发言的字数", "0", 1),
    ("ctx_items", "int", "context", "同帖/私信", "上下文条数", "0", 1),
    # ---- 举报人 ----
    ("reporter_reports_24h", "int", "reporter", "cases", "举报人 24h 举报次数（不含本案）", "0（未绑定）", 1),
    ("reporter_verified", "bool", "reporter", "c_users", "举报人账号存在且已绑定", "False", 1),
    ("reporter_credibility", "int?", "reporter", "c_users.credibility", "举报信用分", "None：按普通优先级", 1),
    ("reporter_valid_rate", "float?", "reporter", "c_users.reports_valid/total", "历史有效举报率", "None：没有历史，不参与判断", 1),
    ("reporter_malicious", "int", "reporter", "audit", "被认定恶意举报的次数", "0", 1),
    ("reporter_target_concentration", "float", "reporter", "cases 24h", "24h 内举报对象最集中的占比（盯着一个人举报）", "0", 1),
    # ---- 去重/历史 ----
    ("open_dup", "str", "dedupe", "cases", "同内容同版本仍在处理中的案件号", "空", 1),
    ("open_dup_id", "int", "dedupe", "cases", "同上，案件 ID", "0", 1),
    ("hist_executed", "str", "dedupe", "cases", "同内容同版本已处罚的案件号", "空", 1),
    ("hist_dismissed", "str", "dedupe", "cases", "复用窗口内核实不违规的案件号", "空", 1),
    ("hist_dismissed_same_rules", "bool", "dedupe", "cases.rules_version", "历史驳回时规则版本与现在一致", "False", 1),
    ("hist_revoked", "bool", "dedupe", "cases", "同内容出现过撤销处罚", "False", 1),
    ("content_changed_since_hist", "bool", "dedupe", "cases.content_hash", "内容在历史案件后改过", "False", 1),
    ("hist_any", "bool", "dedupe", "cases", "有任何历史案件", "False", 1),
    ("distinct_reporters_24h", "int", "cluster", "cases", "24h 内举报同一对象的不同举报人数", "0", 1),
    ("cluster_low_cred_ratio", "float", "cluster", "cases+c_users", "其中低信用/新账号占比（疑似刷举报）", "0", 1),
    ("confirmed_hash_hit", "str", "asset", "cases", "相同哈希内容在别处被人工确认处罚过", "空", 1),
    ("confirmed_hash_rule", "str", "asset", "cases", "上述案件的规则", "缺失时不存在该键", 1),
    # ---- 内容 ----
    ("entities", "dict", "content", "textnorm.extract_entities", "手机号/证件号/微信/QQ/Telegram/域名/链接（原文+标准化+数字视图三处抽取）", "空字典", 1),
    ("n_phone", "int", "content", "entities", "手机号个数", "0", 2),
    ("n_id", "int", "content", "entities", "证件号个数", "0", 2),
    ("n_wx", "int", "content", "entities", "微信+QQ+Telegram 个数", "0", 2),
    ("n_url", "int", "content", "entities", "域名个数", "0", 2),
    ("n_url_external", "int", "content", "entities+cfg.link_whitelist", "白名单外的域名个数", "0", 2),
    ("has_contact", "bool", "content", "上面几项", "有站外联系方式", "False", 2),
    ("norm_text", "str", "content", "textnorm.normalize", "标准化后的全部版本文本（前 2000 字），只给正则规则匹配，不当证据", "空", 1),
    ("simhash", "str", "content", "textnorm.simhash", "64 位 SimHash（近似重复）", "空", 1),
    ("has_quote", "bool", "content", "textnorm.quotes", "含引号/转述", "False", 1),
    ("lex_*", "list", "content", "cfg.risk_lexicon + 风险资产库", "各类风险词命中（原文+标准化文本）", "空列表", 2),
    ("quoted_*", "bool", "content", "lex_* + quotes", "该类风险词全部出现在引用里（不豁免，只提示）", "False", 1),
    ("marketing", "bool", "content", "lex_marketing", "营销词命中", "False", 1),
    ("known_scam_id", "list", "asset", "HR-KNOWN-SCAM + 风险资产库", "已人工确认的诈骗标识命中", "空列表", 2),
    ("asset_hits", "list", "asset", "风险资产库（已审核、未过期）", "命中的资产（类型/值/置信度）。命中≠违规", "空列表", 1),
    ("asset_block", "bool", "asset", "风险资产库", "命中高置信黑名单资产", "False", 1),
    ("asset_exempt", "bool", "asset", "风险资产库", "命中豁免/正常实体资产", "False", 1),
    ("hit_ids", "list", "hard", "match_hard_rules", "命中的硬规则", "空", 1),
    ("hit_protect", "bool", "hard", "match_hard_rules", "命中 protect 档硬规则", "False", 1),
    ("hit_flag", "bool", "hard", "match_hard_rules", "命中 flag 档硬规则", "False", 1),
    ("hit_any", "bool", "hard", "match_hard_rules", "命中任何硬规则", "False", 1),
    ("blocklist_hit", "bool", "hard", "HR-BLOCKLIST", "命中黑名单词", "False", 1),
    ("self_disclosed", "bool", "hard", "is_self_disclosure", "号码属于本人公开", "False", 1),
    ("injection", "bool", "hard", "detect_injection", "疑似对审核系统的指令", "False", 1),
    # ---- 被举报人 ----
    ("accused_status", "str", "accused", "c_users.status", "normal/muted/banned", "空", 1),
    ("accused_new", "bool", "accused", "c_users.joined", "注册不足 7 天", "False", 1),
    ("accused_official", "bool", "accused", "cfg.official_accounts", "官方账号", "False", 1),
    ("whitelisted", "bool", "accused", "cfg+entities", "官方/报备广告账号，或只含白名单链接", "False", 1),
    ("impersonation_name", "bool", "accused", "昵称", "昵称像官方但不是官方账号", "False", 1),
    ("prior_same_category", "int", "accused", "violations（未撤销）", "同类违规次数", "0", 1),
    ("prior_total", "int", "accused", "violations（未撤销）", "违规总次数（只排序，不做规则条件：样本标签泄露风险）", "0", 1),
    ("posted_after_ban", "bool", "accused", "violations", "封禁后仍发帖", "False", 1),
    ("repeat_posts", "int", "behavior", "c_posts", "窗口内高相似度重复帖数", "0", 1),
    ("repeat_boards", "int", "behavior", "c_posts", "重复帖覆盖的版块数", "0", 1),
    ("acct_age_days", "int?", "behavior", "c_users.joined", "账号年龄（相对内容发布时间）", "None：不参与", 1),
    ("posts_5m", "int", "behavior", "c_posts", "参照点前 5 分钟发帖数", "0", 1),
    ("posts_1h", "int", "behavior", "c_posts", "前 1 小时发帖数", "0", 1),
    ("posts_24h", "int", "behavior", "c_posts", "前 24 小时发帖数", "0", 1),
    ("posts_7d", "int", "behavior", "c_posts", "前 7 天发帖数", "0", 1),
    ("posts_30d", "int", "behavior", "c_posts", "前 30 天发帖数", "0", 1),
    ("boards_24h", "int", "behavior", "c_posts", "24h 内发帖版块数", "0", 1),
    ("dup_rate_24h", "float", "behavior", "c_posts+simhash", "24h 内近似重复帖占比", "0（少于 2 帖）", 1),
    ("ext_link_posts_7d", "int", "behavior", "c_posts+entities", "7 天内含站外联系方式的帖数", "0", 1),
    ("burst_ratio_24h", "float", "behavior", "c_posts", "24h 发帖 / 30 天日均（突发）", "0", 1),
    ("violations_30d", "int", "behavior", "violations", "参照点前 30 天违规次数", "0", 1),
    ("dm_targets_7d", "int", "behavior", "c_messages", "7 天内私信的不同对象数（骚扰/引流）", "0", 1),
    ("entity_shared_accounts", "int", "asset", "c_posts", "同样联系方式 7 天内被多少其他账号发过", "0", 1),
    # ---- 模型/检索信号（V0.5/V0.6 写入，影子） ----
    ("ml_scores", "dict", "model", "app.ml", "内容模型各类别校准后概率", "空：模型未启用", 1),
    ("ml_behavior", "float?", "model", "app.ml", "行为模型风险分", "None", 1),
    ("ml_malicious_report", "float?", "model", "app.ml", "恶意举报风险分", "None", 1),
    ("vec_top", "list", "retrieval", "app.vectors", "相似案例（库/标签/分数）", "空", 1),
    ("vec_violation_sim", "float", "retrieval", "app.vectors", "与违规案例库最高相似度", "0", 1),
    ("vec_normal_sim", "float", "retrieval", "app.vectors", "与正常案例库最高相似度", "0", 1),
]

REGISTRY = {n: {"name": n, "type": t, "group": g, "source": s, "logic": lg, "missing": m, "version": v}
            for n, t, g, s, lg, m, v in _F}
PREFIXES = [n[:-1] for n in REGISTRY if n.endswith("*")]


def known(name: str) -> bool:
    if name in REGISTRY or any(name.startswith(p) for p in PREFIXES):
        return True
    if name.startswith("d_"):  # V2 No.004：后台配置的衍生特征（derived.py，走统一生命周期）
        from . import derived
        return derived.known(name)
    return False


def unknown(names) -> list[str]:
    return sorted(n for n in names if not known(n))


def listing() -> list[dict]:
    from . import derived
    return [dict(v) for v in REGISTRY.values()] + derived.listing()

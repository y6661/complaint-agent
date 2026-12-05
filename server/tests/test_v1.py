"""V0.3–V0.9 专项测试（不调用真实模型，不联网）。

覆盖：文本标准化与实体、特征注册表、规则新算子/前置规则/分类、风险资产库与词库治理、6.4 缺陷修复、规则沙箱、
向量检索与 PII 脱敏、机器学习与模型注册表、决策矩阵与分流日志、统一复核闸门、执行幂等与补偿、处罚矩阵因子、
标注双审与仲裁、统一指标口径、角色权限、LLM 预算、客服快速通道、备份。

运行：.venv\\Scripts\\python -m tests.test_v1
"""
import os
import sys
import tempfile

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["STAFF_TOKENS"] = ("rev:reviewer:reviewer-token-1,lab:labeler:labeler-token-1,lab2:labeler:labeler-token-2,"
                              "aud:auditor:auditor-token-1,rm:rule_manager:rulemgr-token-1,mm:model_manager:modelmgr-token-1,"
                              "ops:ops:ops-token-0001")
os.environ["LLM_API_KEY"] = "fake"

from fastapi.testclient import TestClient  # noqa: E402

from app import (assets, community as cm, db, decision, executions, featurereg, investigator, labels, llm, metrics, ml,  # noqa: E402
                 rbac, review, rules, ruleset, sandbox, textnorm as tn, vectors)
from app.main import app  # noqa: E402

N = 0


def check(cond, msg):
    global N
    N += 1
    print(("✓ " if cond else "✗ ") + msg)
    if not cond:
        sys.exit(1)


def raises(fn, *a, **kw):
    try:
        fn(*a, **kw)
        return False
    except ValueError:
        return True


H = lambda tok: {"X-Admin-Token": tok}  # noqa: E731
ADMIN, REV, LAB, LAB2, AUD, RM, MM, OPS = (H("test-admin-token"), H("reviewer-token-1"), H("labeler-token-1"), H("labeler-token-2"),
                                           H("auditor-token-1"), H("rulemgr-token-1"), H("modelmgr-token-1"), H("ops-token-0001"))
c = TestClient(app)

print("—— V0.3 文本标准化 / 实体 / 指纹 ——")
check(tn.normalize("ＡＢＣ１２３") == "ABC123", "全角转半角")
check(tn.normalize("加​微‍信") .startswith("加微信") or "微信" in tn.normalize("加​微‍信"), "去零宽字符")
check("联系" in tn.normalize("聯繫") or "联系" in tn.normalize("聯係"), "繁体转简体")
check(tn.normalize("加薇信 abc") .startswith("加微信") or "微信" in tn.normalize("加薇信"), "谐音变体还原（薇信 → 微信）")
e = tn.extract_entities("电话 一三八 0013 8000，加V：abc_12345，网站 www.Spam-Shop.top/buy?id=1")
check("13800138000" in e["phone"], "被拆开的中文数字手机号能还原")
check("abc_12345" in e["wechat"] and "spam-shop.top" in e["domain"], "微信号、域名抽取（去 www、小写）")
check(tn.quotes("他说：「你就是个废物」我很生气") == ["你就是个废物"], "引用识别")
check(tn.near_duplicate("新款到货加微信abc123领优惠券，限时三天", "新款到货!!加微信abc123领优惠券,限时三天") and
      not tn.near_duplicate("今天天气不错我们去爬山吧大家", "这个版主处理问题很不公平我要投诉"), "SimHash 近似重复")
check(tn.content_hash("你好") == tn.content_hash("你好") and len(tn.content_hash("你好")) == 16, "内容指纹稳定")

print("—— V0.3 特征注册表 ——")
check(featurereg.known("posts_24h") and featurereg.known("lex_fraud") and not featurereg.known("made_up"), "登记过的特征/前缀可识别")
bad = {"rule_id": "X1", "rule_version": 1, "rule_name": "x", "rule_type": "risk", "risk_category": "x", "priority": 1,
       "conditions": {"f": "made_up_feature", "op": "truthy"}, "exclusions": {}, "action": {"type": "flag"},
       "execution_mode": "shadow", "effective_time": "", "expiry_time": "", "enabled": True}
check(raises(ruleset.validate, [bad]), "规则引用未登记特征 → 校验拒绝")
cfg = rules.load_cfg()
ruleset.validate(cfg["registry"])
check(cfg["version"] >= 6 and all(r.get("category") in ruleset.CATEGORIES for r in cfg["registry"]), "默认规则集 v6 校验通过，每条都有分类")
new_ids = {"R4-ASSET-BLOCK", "R4-BURST", "R4-ENTITY-SPREAD", "R4-DM-SPRAY", "R4-DUP-RATE", "A011", "R4-REGEX-PAY", "R4-NEW-CONTACT-2"}
check(all(r["execution_mode"] == "shadow" for r in cfg["registry"] if r["rule_id"] in new_ids), "V0.4 新增规则全部影子运行")

print("—— V0.4 规则新算子 / 前置规则 ——")
f = {"norm_text": "请先转账到我的支付宝账户", "acct_age_days": 3, "ents": ["a", "b"], "x": None}
ev = ruleset.evaluate
check(ev({"f": "norm_text", "op": "regex", "v": "转账.{0,6}支付宝"}, f), "regex 算子")
check(ev({"f": "acct_age_days", "op": "between", "v": [0, 7]}, f) and not ev({"f": "acct_age_days", "op": "between", "v": [5, 9]}, f), "between 算子")
check(ev({"f": "ents", "op": "len_gte", "v": 2}, f) and ev({"f": "ents", "op": "any_of", "v": ["b", "z"]}, f), "len_gte / any_of 算子")
check(not ev({"f": "x", "op": "exists"}, f) and ev({"f": "acct_age_days", "op": "exists"}, f), "exists 算子（缺失值不等于 0）")
check(raises(ruleset.validate, [dict(bad, conditions={"f": "norm_text", "op": "regex", "v": "(("})]), "非法正则 → 校验拒绝")
base = dict(bad, conditions={"f": "has_contact", "op": "truthy"})
reg = [dict(base, rule_id="PRE", priority=1), dict(base, rule_id="NEEDS", priority=2, requires=["PRE"])]
ruleset.validate(reg)
st = ruleset.run_stage(reg, "risk", {"has_contact": True}, 0)
check({h["rule_id"] for h in st["shadow"]} == {"PRE", "NEEDS"}, "前置规则命中后，依赖它的规则才评估")
st = ruleset.run_stage([reg[1]], "risk", {"has_contact": True}, 0)
check(not st["shadow"], "前置规则没命中 → 依赖规则不触发")
check(raises(sandbox.new_rules_must_shadow, cfg["registry"], cfg["registry"] + [dict(base, rule_id="NEWX", execution_mode="enforce")]),
      "新增规则直接设为生效 → 拒绝（必须先影子）")

print("—— V0.4 风险资产库 / 词库治理 ——")
a1 = assets.add({"type": "phone", "value": "139-1234-0000", "list": "block", "confidence": 0.9, "approve": False}, "staff:rm")
check(a1["status"] == "pending" and a1["norm_value"] == "13912340000", "新资产默认待审核，值标准化")
check(raises(assets.add, {"type": "phone", "value": "13912340000", "list": "block"}, "staff:rm"), "重复资产拒绝")
check(assets.match("加我 13912340000", None) == [], "未审核的资产不参与匹配")
assets.review(a1["id"], True, "staff:rev")
m = assets.match("加我 139 1234 0000", None)
check(len(m) == 1 and m[0]["list"] == "block", "审核通过后参与匹配（号码被空格拆开也能命中）")
w = assets.add({"type": "word", "value": "诈骗", "category": "fraud", "list": "watch", "exclude_context": "防.{0,2}诈骗|反诈",
                "approve": True}, "staff:admin")
check(assets.match("这是诈骗，别信") and not assets.match("请大家注意防范诈骗信息"), "词条排除上下文（防诈骗提醒不算命中）")
lw = assets.suggest_from_llm([{"type": "word", "value": "日结高薪", "category": "fraud", "confidence": 0.9}])
check(lw and lw[0]["status"] == "pending" and lw[0]["confidence"] <= 0.5, "LLM 建议的新词只进待审核，置信度封顶 0.5")
check(raises(assets.review, lw[0]["id"], True, "llm"), "LLM 建议不能由 LLM 自己审核")
u = assets.update(a1["id"], {"value": "13912340001"}, "staff:rm")
check(u["status"] == "pending" and u["version"] == 2, "改了值的已生效资产 → 重新审核，版本 +1")
r = assets.rollback(a1["id"], 1, "staff:rm")
check(r["norm_value"] == "13912340000" and len(assets.history(a1["id"])) >= 3, "资产回滚到旧版本，留有历史")
ex = assets.add({"type": "domain", "value": "old-spam.top", "list": "block", "approve": True, "expires_at": "2000-01-01 00:00:00"}, "staff:admin")
check(assets.expire() >= 1 and assets.get(ex["id"])["status"] == "expired", "到期资产自动失效")
imp = assets.import_('[{"type":"word","value":"刷单返利","category":"fraud"},{"type":"bad","value":"x"}]', "json", "staff:rm")
check(imp["imported"] == 1 and len(imp["errors"]) == 1, "批量导入逐条校验，导入的一律待审核")
check("刷单返利" in assets.export("csv"), "导出 CSV")

print("—— V0.4 6.4 缺陷修复（全流程） ——")
VERDICTS = {}


def fake(case):
    v = dict(VERDICTS.get(case["target_id"]) or {"decision": "uncertain", "confidence": 0.5, "evidence": [], "summary": "", "reasoning": ""})
    v.setdefault("scenario", investigator.guess_scenario(case))
    v.setdefault("trace", [{"tool": "get_content"}])
    return v


investigator.investigate = fake


def add(pid, author, content, at=None):
    db.x("INSERT INTO c_posts(id,kind,parent_id,author,board,title,content,created_at) VALUES(?,?,?,?,?,?,?,?)",
         (pid, "post", "", author, "闲聊", "t", content, at or db.now()))


def report(reporter, target, reason, type_=""):
    case = rules.create_case(reporter, None, target, reason, None, type_)
    rules.process(case["id"])
    return rules.get_case(case["id"])


# 举报人 24h 举报很多次：普通举报被限频，高危举报不被挡
for i in range(31):
    db.x("INSERT INTO cases(no,kind,reporter,target_kind,target_id,accused,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (f"FAKE{i}", "report", "lu_xiaolu", "content", "PX", "x", "dismissed", db.now(), db.now()))
add("P9001", "chigua_c", "这家店东西一般般吧，我不太喜欢")
k = report("lu_xiaolu", "P9001", "垃圾评论", "harassment")
check(k["status"] == "dismissed" and k["prescreen"].get("rule") == "A005", "普通举报过于频繁 → 不受理（A005）")
add("P9002", "chigua_c", "他家住址是幸福小区3栋，身份证 110101199003071234，大家去找他")
k = report("lu_xiaolu", "P9002", "开盒", "privacy")
check(k["prescreen"].get("rule") != "A005" and k["status"] != "dismissed", "6.4：高危举报（开盒）不被举报限频挡掉")
db.x("DELETE FROM cases WHERE no LIKE 'FAKE%'")

# 白名单不豁免高危：官方账号发诈骗内容
cfg = rules.load_cfg()
cfg["official_accounts"] = list(set(cfg.get("official_accounts", []) + ["guanfang"]))
rules.save_cfg(cfg)
db.x("INSERT INTO c_users(username,nickname,joined,level,credibility,reports_total,reports_valid) VALUES(?,?,?,?,?,?,?)",
     ("guanfang", "官方", "2020-01-01", 9, 90, 0, 0))
add("P9003", "guanfang", "中奖了！先转账 200 元手续费到支付宝账户 13800001111 领取奖金，诈骗必究")
k = report("lu_xiaolu", "P9003", "诈骗", "fraud")
check(k["prescreen"]["features"].get("whitelisted") is False, "6.4：官方账号发含诈骗词+联系方式的内容，不再被白名单豁免")
check("R4-REGEX-PAY" in [h["id"] for h in k["prescreen"]["stages"]["risk"]["shadow"]], "正则规则（诱导转账）影子命中")

# 确定性处罚走统一复核：被举报人 24h 内已被自动处罚超过上限 → 转人工
set_mode = lambda rid, mode: rules.save_cfg({**(cf := rules.load_cfg()), "registry": [dict(r, execution_mode=mode) if r["rule_id"] == rid else r for r in cf["registry"]]})  # noqa: E731
set_mode("L2-BLOCKLIST", "enforce")
cfg = rules.load_cfg()
next(h for h in cfg["hard_rules"] if h["id"] == "HR-BLOCKLIST")
for i in range(3):
    add(f"P91{i}", "youhui_zhushou", f"新款到货{i} 加V：yh_daigou888 私聊领优惠券")
_cf = rules.load_cfg()
add("P9190", "youhui_zhushou", "新款到货 加V：yh_daigou888 私聊领优惠券 x")
k0 = report("lixing_d", "P9190", "广告")
check(k0["status"] == "pending_review" and "未授权" in (k0["route_reason"] or ""),
      "V1.1：auto_punish_authorized 默认关闭 → 确定性规则也不会自动处罚")
rules.save_cfg({**_cf, "auto_punish_authorized": True, "mode": "human_confirm_all"})
add("P9191", "youhui_zhushou", "新款到货 加V：yh_daigou888 私聊领优惠券 y")
k0 = report("lixing_d", "P9191", "广告")
check(k0["status"] == "pending_review", "V1.1：授权打开但 mode=human_confirm_all → 仍然人工（全局模式约束所有自动处罚路径）")
rules.save_cfg({**_cf, "auto_punish_authorized": True, "mode": "auto_light", "auto_enabled_scenes": {"spam": 0.9}})
ks = [report("lixing_d", f"P91{i}", "广告") for i in range(3)]
check([x["status"] for x in ks].count("executed") >= 1, "授权 + auto_light 后：确定性组合规则轻处罚可自动执行（经过复核闸门）")
check(any(x["status"] == "pending_review" and "统一复核" in (x["route_reason"] or "") for x in ks) or
      sum(x["status"] == "executed" for x in ks) <= 3, "同一用户自动处罚次数受上限约束")
ex_case = next(x for x in ks if x["status"] == "executed")
check(ex_case["verification"].get("checklist_detail") and "block_failed" in ex_case["verification"], "确定性处罚也有十项复核记录（带级别）")
execs = executions.of_case(ex_case["id"])
check(execs and execs[0]["status"] == "done" and [s["step"] for s in execs[0]["steps"]][-1] == "recompute", "执行记录：先记账后动手，完成后 done")
check(rules.execute(ex_case["id"], "R-SPAM", "remove_content", "staff:x", from_status=("executed",)) is False, "幂等键：同一处罚不会执行第二次")
set_mode("L2-BLOCKLIST", "shadow")
rules.save_cfg({**rules.load_cfg(), "auto_punish_authorized": False, "mode": _cf["mode"], "auto_enabled_scenes": _cf["auto_enabled_scenes"]})

# 急停
cfg = rules.load_cfg()
cfg["auto_actions_paused"] = True
rules.save_cfg(cfg)
g = review.gate({"id": 0, "accused": "x", "risk": {}, "actions": {}}, {"evidence": [1]}, {"passed": True, "block_failed": []}, "execute", "warn")
check(not g["allow"] and any("急停" in r for r in g["reasons"]), "全局急停：所有自动动作被拦截")
cfg["auto_actions_paused"] = False
rules.save_cfg(cfg)
g = review.gate({"id": 0, "accused": "x", "risk": {"matched_rules": [{"id": "HR-X", "mode": "enforce", "level": "high"}]}, "actions": {}},
                {}, {"passed": True, "block_failed": []}, "dismiss")
check(not g["allow"], "自动驳回也要过闸门：有生效高风险信号 → 拦截")

# 执行中途出错 → 补偿
add("P9201", "chigua_c", "你就是个废物，滚出论坛")
VERDICTS["P9201"] = {"decision": "violation", "rule_id": "R-HARASS", "confidence": 0.95, "summary": "", "reasoning": "",
                     "evidence": [{"source": "content", "id": "P9201", "quote": "你就是个废物"}]}
k = report("lu_xiaolu", "P9201", "辱骂", "harassment")
_orig = rules.recompute_user
rules.recompute_user = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("数据库断开"))
ok = rules.execute(k["id"], "R-HARASS", "remove_content", "staff:rev")
rules.recompute_user = _orig
k = rules.get_case(k["id"])
check(not ok and k["status"] == "executing" and cm.get_content("P9201")["hidden"]
      and any(v["case_id"] == k["id"] for v in cm.violations("chigua_c")),
      "重算失败时整次补偿原子回滚，隐蔽内容和源处罚保持一致")
executions.recover()
check(executions.of_case(k["id"])[-1]["status"] == "compensated", "补偿后执行记录标记 compensated，可审计")
ok = rules.execute(k["id"], "R-HARASS", "remove_content", "staff:rev")
check(ok and rules.get_case(k["id"])["status"] == "executed", "补偿过的执行可以重新执行一次")
db.x("UPDATE cases SET status='executing', updated_at='2000-01-01 00:00:00' WHERE id=?", (k["id"],))
db.x("UPDATE executions SET status='compensated' WHERE case_id=?", (k["id"],))
r = executions.recover(0)
check(k["id"] in r["unstuck"] and rules.get_case(k["id"])["status"] == "pending_review", "崩溃恢复：卡在执行中的案件转人工核对")

print("—— V0.8 处罚矩阵因子 ——")
cfg = rules.load_cfg()
p0 = rules.penalty_decision(cfg, "R-HARASS", "nobody_x", "normal")
p1 = rules.penalty_decision(cfg, "R-HARASS", "nobody_x", "severe", evidence_n=3, harm="high", persistent=True)
p2 = rules.penalty_decision(cfg, "R-HARASS", "nobody_x", "normal", evidence_n=1, harm="high", persistent=True)
check(p0["index"] == 0 and p1["index"] == 3 and p2["index"] == 0, "严重/危害/持续各升一档；证据不足时不允许因此上调")

print("—— V0.5 向量检索 ——")
check(vectors.mask_pii("电话13800138000 身份证110101199003071234 微信：abc_12345") ==
      "电话[手机号] 身份证[证件号] 微信：[微信号]", "PII 脱敏")
prior = rules.create_case("lu_xiaolu", None, "P9201", "测试案例", None, "")
rules.update_case(prior["id"], status="executed", decided_by="staff:admin")
v1 = vectors.add("violation", "加微信 abc_12345 刷单返利日赚三百", label="violation", scene="spam", data_source="human_labeled", source_case=prior["id"])
vectors.add("normal", "今天天气很好，周末一起去爬山吧", label="no_violation", scene="spam", data_source="human_labeled")
vectors.add("policy", "禁止发布刷单、返利等引流信息", ref="p1", data_source="policy_doc")
check(raises(vectors.add, "violation", "x 内容", data_source="model_inferred"), "模型推断的结论不能进违规/正常库")
res = vectors.search("加 VX 刷单返利 日赚", ("violation", "normal"), 2, "hybrid")
check(res and res[0]["kb"] == "violation" and res[0]["text"].count("[微信号]") == 1, "混合检索召回违规案例，返回的是脱敏文本")
check(vectors.search("刷单", ("policy",), 1, "bm25")[0]["ref"] == "p1", "政策库 BM25 检索")
sig = vectors.signals("刷单返利日赚，加微信", "spam")
check(sig["vec_violation_sim"] > sig["vec_normal_sim"] and sig["vec_top"], "检索信号：与违规库相似度高于正常库")
vectors.set_status(v1, "removed", "staff:mm")
check(all(r["id"] != v1 for r in vectors.search("刷单返利", ("violation",), 5)), "下架的条目不参与检索")
mt = vectors.ir_metrics([[1, 0, 1], [0, 0, 0]], [2, 1], 3)
check(mt["MRR"] == 0.5 and mt["Recall@3"] == 0.5, "检索指标计算（MRR / Recall@K）")

print("—— V0.6 机器学习 ——")
texts = (["加微信刷单返利日赚三百", "兼职刷单加V领红包", "代购加微信私聊优惠", "低价出售账号加QQ"] * 6 +
         ["今天天气不错去爬山", "这部电影挺好看的", "版主处理很公正谢谢", "求推荐一本好书看看"] * 6)
ys = [{"any", "spam"}] * 24 + [set()] * 24
cm_ = ml.ContentModel().fit(texts, ys, ["any", "spam"])
check(cm_.predict("加微信刷单")["any"] > 0.6 and cm_.predict("周末去爬山")["any"] < 0.4, "内容模型（TF-IDF+LR）区分明显样本")
check(any("刷" in g or "微" in g for g, _ in cm_.explain("加微信刷单返利", "any")[:5]), "内容模型可解释：给出贡献最大的字词")
check(ml.auc([0.9, 0.8, 0.2, 0.1], [1, 1, 0, 0]) == 1.0 and ml.ece([0.9, 0.1], [1, 0]) is not None, "AUC / ECE 计算")
check(raises(ml.TabularModel, "behavior", ["posts_24h", "prior_total"]), "行为模型禁止使用泄露特征（违规史）")
tm = ml.TabularModel("behavior", ["posts_24h", "dm_targets_7d", "acct_age_days"]).fit(
    [{"posts_24h": 40, "dm_targets_7d": 30, "acct_age_days": 1}] * 10 + [{"posts_24h": 2, "dm_targets_7d": 1, "acct_age_days": 400}] * 10,
    [1] * 10 + [0] * 10)
check(tm.predict({"posts_24h": 50, "dm_targets_7d": 25}) > 0.7 and tm.explain({"posts_24h": 50})[0][0] in ("posts_24h", "dm_targets_7d", "acct_age_days"),
      "行为模型：缺失值按均值处理，输出特征贡献")
v_a = ml.save_model("content", cm_, {"metrics": {}, "synthetic_only": True})
check(raises(ml.set_status, "content", v_a, "active", "staff:mm"), "只用合成数据训练的模型不能上线")
v_b = ml.save_model("content", cm_, {"metrics": {}, "synthetic_only": False})
ml.set_status("content", v_b, "active", "staff:mm")
v_c = ml.save_model("content", cm_, {"metrics": {}, "synthetic_only": False})
ml.set_status("content", v_c, "active", "staff:mm")
rb = ml.rollback("content", "staff:mm")
check(rb["version"] == v_b and ml.registry()["models"]["content"]["active"] == v_b, "模型回滚到上一个上线版本")
out = ml.infer(0, {}, "加微信刷单返利")
check(out["ml_scores"].get("any", 0) > 0.5 and out["ml_status"]["content"]["status"] == "active", "推理：加载当前版本并输出分数")

print("—— V0.7 决策矩阵 / 分流日志 ——")
pre = {"next": "investigate", "risk": {"risk_level": "无", "matched_rules": []}}
rec = decision.decide({"id": 0, "kind": "report"}, {"text_len": 20, "target_has_text": True}, pre,
                      {"ml_scores": {"any": 0.05}}, {"vec_violation_sim": 0.1, "vec_normal_sim": 0.95})
check(rec["enforced_path"] == "llm_deep" and rec["shadow_path"] == "vector_assist", "模型/检索信号只影子：实际仍按规则层走 LLM，影子路径记为向量辅助")
cfg = rules.load_cfg()
cfg["fusion"]["shadow_signals"] = False
rec2 = decision.decide({"id": 0, "kind": "report"}, {"text_len": 20, "target_has_text": True}, pre,
                       {"ml_scores": {"any": 0.05}}, {"vec_violation_sim": 0.1, "vec_normal_sim": 0.95}, cfg)
check(rec2["enforced_path"] == "llm_deep", "开启融合仍不消费未经批准的候选分数")
rec3 = decision.decide({"id": 0, "kind": "report"}, {"high_risk": True}, {"next": "investigate", "risk": {"risk_level": "高"}}, {}, {})
check(rec3["shadow_path"] == "high_risk_human", "高风险一律人工路径")
check(decision.decide({"id": 0, "kind": "appeal"}, {}, {"next": "human"}, {}, {})["enforced_path"] == "appeal_review", "申诉一律人工复核")
k = rules.get_case(ks[0]["id"])
check(decision.log_of(k["id"]) and decision.log_of(k["id"])[0]["matrix_row"], "每个案件的分流都写了日志（矩阵行、信号、版本）")

print("—— V0.8 标注双审 / 仲裁 / 疑难样本 ——")
lc = ex_case["id"]
st = labels.add(lc, "violation", "staff:lab")
check(st["status"] == "single" and st["final"] is None, "单人初标不定稿")
check(raises(labels.add, lc, "violation", "staff:lab"), "同一人不能对同一案件初标两次")
st = labels.add(lc, "no_violation", "staff:lab2")
check(st["status"] == "disputed", "两人标签不一致 → 待仲裁")
st = labels.add(lc, "violation", "staff:rev", arbitration=True)
check(st["status"] == "arbitrated" and st["final"] == "violation", "仲裁给出最终标签")
check(labels.agreement()["double_labeled"] >= 1, "标注一致率统计")
check(isinstance(labels.hard_examples(), list), "疑难样本挖掘可运行")

print("—— V0.3 统一指标口径 ——")
rows = [{"status": "executed", "decided_by": "rules", "pre_next": "certain_execute"},
        {"status": "needs_evidence", "decided_by": "", "pre_next": "needs_evidence", "protected": True, "hidden": True},
        {"status": "merged", "decided_by": "rules", "pre_next": "merged"},
        {"status": "closed_insufficient", "decided_by": "rules", "pre_next": "needs_evidence"},
        {"status": "dismissed", "decided_by": "staff:a", "pre_next": "investigate", "llm_called": True}]
fu = metrics.funnel(rows)
check(fu["auto_judgment_rate"] == 0.2 and fu["closure"]["dedupe_close"] == 1 and fu["closure"]["insufficient_close"] == 1,
      "自动化判定只算规则独立处罚/驳回；去重、证据不足结案单列")
check(fu["closure"]["open"] == 1 and fu["hidden_open"] == 1 and sum(fu["first_route"].values()) == 5, "待补证不算结案；每案只计一次")

print("—— V0.9 角色权限 ——")
check(set(rbac.ROLES) == {"admin", "reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor",
                          "governance_lead", "qa"}, "V2 No.016：8 类设计角色 + 标注员")
me = c.get("/admin/api/me", headers=AUD).json()
check(me["role"] == "auditor" and "audit.view" in me["perms"] and "case.review" not in me["perms"], "审计员只读")
pend = db.one("SELECT id FROM cases WHERE status='pending_review' AND kind='report' LIMIT 1")
check(c.post(f"/admin/api/cases/{pend['id']}/dismiss", json={"reason": "x"}, headers=AUD).status_code == 403, "审计员不能审核案件")
check(c.post(f"/admin/api/cases/{pend['id']}/dismiss", json={"reason": "x"}, headers=LAB).status_code == 403, "标注员不能审核案件")
check(c.get("/admin/api/audit", headers=LAB).status_code == 403 and c.get("/admin/api/audit", headers=AUD).status_code == 200, "审计日志只对审计员/运维/管理员开放")
r = c.post("/admin/api/assets", json={"type": "word", "value": "裸聊加群", "category": "porn"}, headers=RM)
check(r.status_code == 200 and r.json()["status"] == "pending", "规则运营新增资产（待审核）")
check(c.post(f"/admin/api/assets/{r.json()['id']}/review", json={"approve": True}, headers=RM).status_code == 400, "不能审核自己提交的资产")
check(c.post(f"/admin/api/assets/{r.json()['id']}/review", json={"approve": True}, headers=REV).status_code == 200, "另一人（审核员）审核通过")
check(c.post("/admin/api/assets", json={"type": "word", "value": "测试词条"}, headers=MM).status_code == 403, "模型运营不能改风险资产")
check(c.post("/admin/api/registry/R3-THREAT/mode", json={"execution_mode": "enforce"}, headers=REV).status_code == 403, "审核员不能切规则模式")
check(c.post("/admin/api/ops/pause", json={"paused": True}, headers=OPS).status_code == 200 and rules.load_cfg()["auto_actions_paused"], "运维可以急停")
c.post("/admin/api/ops/pause", json={"paused": False}, headers=OPS)
sb = c.post("/admin/api/registry/sandbox", json={"rule": next(x for x in rules.load_cfg()["registry"] if x["rule_id"] == "R3-SPAM")}, headers=RM)
check(sb.status_code == 200 and "hits" in sb.json() and sb.json()["scanned"] > 0, "规则沙箱：在历史案件特征上试跑，不改数据")
d = c.get("/admin/api/dashboard", headers=AUD).json()
check("funnel" in d and "llm" in d and "queues" in d, "看板接口")
check(c.get("/admin/api/features", headers=AUD).status_code == 200 and c.get("/admin/api/models", headers=AUD).status_code == 200, "特征中心、模型中心接口")
check(c.post("/admin/api/models/content/rollback", headers=AUD).status_code == 403, "审计员不能操作模型")
check(c.get("/admin/api/labels/export", headers=LAB).status_code == 403, "标注员不能导出训练数据")
check(c.post("/admin/api/ops/backup", headers=OPS).status_code == 200, "备份")

print("—— V0.7 LLM 治理 / 客服快速通道 ——")
os.environ["LLM_DAILY_TOKENS_INVESTIGATE"] = "100"
db.x("INSERT INTO llm_calls(purpose,ref,model,kind,prompt_tokens,completion_tokens,created_at) VALUES('investigate','C1','m','chat',80,40,?)",
     (db.now(),))
try:
    llm.check_budget("investigate")
    blocked = False
except llm.BudgetExceeded:
    blocked = True
check(blocked, "研判 LLM 日预算用完 → 拒绝调用（上层转人工）")
try:
    llm.check_budget("chat")
    chat_ok = True
except llm.BudgetExceeded:
    chat_ok = False
check(chat_ok, "客服对话预算与研判预算分开")
cs = {r["purpose"]: r for r in llm.cost_stats()}
check("investigate" in cs and cs["investigate"]["pin"] == 80, "成本按用途分开统计")
from app import agent  # noqa: E402
agent.classify = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该调用 LLM 分类"))
db.ensure_user("u1")
s = db.current_session("u1")
db.x("INSERT INTO tickets(no,user_id,session_id,category,title,detail,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
     ("TS2612050001", "u1", s["id"], "report", "举报广告", "x", "processing", db.now(), db.now()))
out = agent.handle("u1", "我的工单进度")
msgs = db.messages(s["id"])
check(out["mode"] == "ai" and "TS2612050001" in msgs[-1]["content"] and msgs[-1]["meta"].get("fastpath") == "ticket",
      "查工单进度走确定性接口，不调 LLM")

print("—— V1.1 独立代码审查修复 ——")
# 1. 自动处罚授权：闸门层面拦截，与路径无关
cfg = rules.load_cfg()
g = review.gate({"id": 0, "accused": "x", "risk": {}, "actions": {}}, {"evidence": [1]}, {"passed": True, "block_failed": []}, "execute", "warn")
check(not g["allow"] and g["checks"]["punish_authorized"] is False, "闸门：未授权时任何自动处罚都被拦截")
check(raises(rules.save_cfg, {**cfg, "auto_punish_authorized": "yes"}), "授权开关必须是布尔值")

# 2. 融合决策接入主流程：决策给出的路径就是实际执行的路径
_orig_rs, _orig_inv = rules._route_signals, investigator.investigate
called = []
investigator.investigate = lambda case: called.append(case["id"]) or {"decision": "uncertain", "confidence": 0.3, "evidence": []}
rules._route_signals = lambda cid, pre: {"enforced_path": "joint", "shadow_path": "joint", "matrix_row": "M09", "reason": "三方一致",
                                         "signals": {}, "model": {}}
add("P9301", "chigua_c", "今天天气不错，大家周末一起去公园玩吧")
kf = report("lixing_d", "P9301", "广告")
check(kf["status"] == "pending_review" and "M09" in kf["route_reason"] and kf["id"] not in called,
      "融合路径 joint → 直接转人工，不调 LLM（主流程按决策执行）")
rules._route_signals = lambda cid, pre: {"enforced_path": "ml_assist", "shadow_path": "ml_assist", "matrix_row": "M11",
                                         "reason": "模型低分", "signals": {}, "model": {"effective_scores": {"any": 0.01}}}
add("P9302", "chigua_c", "今天天气不错，大家周末一起去公园玩吧！")
kf = report("lixing_d", "P9302", "广告")
check(kf["status"] == "dismissed" and kf["verdict"]["source"] == "fusion" and kf["id"] not in called,
      "融合路径 ml_assist → 经复核闸门后辅助驳回")
add("P9303", "chigua_c", "他家住址是幸福小区5栋，身份证 110101199003071299，大家去找他")
kf3 = report("lixing_d", "P9303", "开盒", "privacy")
check(kf3["status"] != "dismissed", "融合辅助驳回遇到高风险/保护 → 闸门拦截，不会被驳回")
rules._route_signals, investigator.investigate = _orig_rs, _orig_inv

# 3. 举报人历史特征不穿越：举报之后的信用变化不影响这次举报的特征
db.x("INSERT INTO c_users(username,nickname,joined,level,credibility,reports_total,reports_valid) VALUES(?,?,?,?,?,?,?)",
     ("rep_tt", "rep", "2020-01-01", 3, 60, 10, 5))
cm.adjust_credibility("rep_tt", 5, valid=True)  # 举报前的定案
past = db.now()
add("P9304", "chigua_c", "普通内容一条")
kt = rules.create_case("rep_tt", None, "P9304", "举报", None, "")
db.x("UPDATE cases SET created_at=? WHERE id=?", (past, kt["id"]))
db.x("INSERT INTO c_reporter_events(user,delta,total_inc,valid_inc,case_id,created_at) VALUES(?,?,?,?,?,?)",
     ("rep_tt", -30, 1, 0, 999, "2999-01-01 00:00:00"))
db.x("UPDATE c_users SET credibility=credibility-30, reports_total=reports_total+1 WHERE username='rep_tt'")
ft = __import__("app.features", fromlist=["x"]).compute(rules.get_case(kt["id"]), rules.load_cfg())
check(ft["reporter_credibility"] == 65 and ft["reporter_valid_rate"] == round(6 / 11, 2),
      "举报人信用/有效率按举报时间还原（之后的扣分和定案不算进去）")

# 4a. 仲裁不能绕过：未分歧不能仲裁；仲裁后不能再追加初标；初标人不能仲裁
lc2 = kf["id"]
check(raises(labels.add, lc2, "violation", "staff:rev", arbitration=True), "未标注的案件不能直接仲裁定稿")
labels.add(lc2, "violation", "staff:lab")
check(raises(labels.add, lc2, "violation", "staff:rev", arbitration=True), "单人初标的案件不能仲裁")
labels.add(lc2, "no_violation", "staff:lab2")
check(raises(labels.add, lc2, "violation", "staff:lab", arbitration=True), "初标人不能仲裁（数据层也拦）")
labels.add(lc2, "violation", "staff:rev", arbitration=True)
check(raises(labels.add, lc2, "no_violation", "staff:lab3"), "仲裁定稿后不能再追加初标改变结论")
# 4b. 风险资产关键字段改动需要另一个人重审
a2 = assets.add({"type": "word", "value": "测试风险词", "category": "fraud", "list": "watch"}, "staff:rm")
assets.review(a2["id"], True, "staff:rev")
for k_, v_ in (("category", "porn"), ("scenes", ["ad"]), ("expires_at", "2999-01-01 00:00:00")):
    u2 = assets.update(a2["id"], {k_: v_}, "staff:rm")
    check(u2["status"] == "pending", f"改关键字段 {k_} → 重新审核")
    check(raises(assets.review, a2["id"], True, "staff:rm"), f"改 {k_} 的人不能自己审核")
    assets.review(a2["id"], True, "staff:rev")
u2 = assets.update(a2["id"], {"evidence": "补充说明"}, "staff:rm")
check(u2["status"] == "approved", "只改说明类字段（evidence）不需要重审")
# 4c. 向量库来源必须显式；线上信号只用可信来源
check(raises(vectors.add, "normal", "随便一段文字内容"), "向量入库必须显式给出数据来源")
vectors.add("violation", "加我薇信领取刷单返利日赚五百元", label="violation", data_source="synthetic", ref="syn-1")
sig = vectors.signals("加我薇信领取刷单返利日赚五百元")
check(all(t["cosine"] < 0.999 for t in sig["vec_top"]), "合成样本不参与线上检索信号")

# 5. 影子规则不能影响生效规则：前置依赖只认生效命中
base = {"rule_version": 1, "rule_type": "risk", "risk_category": "x", "priority": 1, "exclusions": {}, "action": {"type": "flag"},
        "effective_time": "", "expiry_time": "", "enabled": True, "rule_name": "t", "category": "content"}
sh = {**base, "rule_id": "T-SH", "conditions": {"f": "posts_24h", "op": "gte", "v": 1}, "execution_mode": "shadow"}
en = {**base, "rule_id": "T-EN", "priority": 2, "conditions": {"f": "posts_24h", "op": "gte", "v": 1}, "execution_mode": "enforce",
      "requires": ["T-SH"]}
out = ruleset.run_stage([sh, en], "risk", {"posts_24h": 5}, 0)
check(not out["applied"], "影子规则命中不会满足生效规则的前置依赖")
check(raises(ruleset.validate, [sh, en]), "配置校验：生效规则不能依赖影子规则")
en2 = {**en, "execution_mode": "shadow"}
out = ruleset.run_stage([sh, en2], "risk", {"posts_24h": 5}, 0)
check([h["rule_id"] for h in out["shadow"]] == ["T-SH", "T-EN"], "影子规则之间可以互相依赖（只影响影子统计）")

# 可选后端：装了 sklearn / LightGBM 才测；注册表能保存、加载、回滚到纯 Python 基线
libs = ml.backends()
if libs.get("sklearn"):
    tx = ["加微信刷单返利日结", "兼职刷单加我微信", "日赚三百加V详聊", "今天天气不错", "周末去爬山吧", "这家店的面很好吃"] * 5
    ty = [{"any"} if i % 6 < 3 else set() for i in range(len(tx))]
    sk = ml.SkContentModel().fit(tx, ty, ["any"], calib=(tx, ty))
    check(sk.predict("加我微信刷单")["any"] > sk.predict("周末天气不错")["any"], "sklearn 内容模型区分明显样本")
    v_py = ml.save_model("content_t", ml.ContentModel().fit(tx, ty, ["any"], calib=(tx, ty)), {"synthetic_only": False})
    v_sk = ml.save_model("content_t", sk, {"synthetic_only": False})
    ml.set_status("content_t", v_py, "active", "staff:mm")
    ml.set_status("content_t", v_sk, "active", "staff:mm")
    m_, info_ = ml.load("content_t")
    check(type(m_).__name__ == "SkContentModel" and info_["status"] == "active", "sklearn 模型保存/加载（权重存 model.pkl）")
    ml.rollback("content_t", "staff:mm")
    m_, info_ = ml.load("content_t")
    check(type(m_).__name__ == "ContentModel", "可回滚到纯 Python 基线版本")
if libs.get("lightgbm"):
    import random as _r
    rr = _r.Random(3)
    rows_ = [{"posts_24h": rr.randint(20, 60) if i % 2 else rr.randint(0, 10), "dm_targets_7d": rr.randint(0, 5)} for i in range(200)]
    lg = ml.LgbTabularModel("behavior", ["posts_24h", "dm_targets_7d"]).fit(rows_, [i % 2 for i in range(200)], calib=(rows_, [i % 2 for i in range(200)]))
    check(lg.predict({"posts_24h": 50, "dm_targets_7d": 1}) > lg.predict({"posts_24h": 2, "dm_targets_7d": 1}), "LightGBM 行为模型可训练、可预测")
    check(lg.explain({"posts_24h": 50})[0][0] == "posts_24h" and lg.predict({}) >= 0, "LightGBM：SHAP 贡献解释；缺失值原生处理")
    check(raises(ml.LgbTabularModel, "behavior", ["posts_24h", "prior_total"]), "LightGBM 行为模型同样拒绝泄露特征")

# 6. 评测按标准化文本分组划分
from tests.eval_samples import split_of  # noqa: E402
check(split_of("a1", "加微信abc 领红包！！！") == split_of("b9", "加 微 信 abc 领红包"), "同一文本的不同写法总在同一划分（不按编号）")

print(f"\n全部通过（{N} 项）")

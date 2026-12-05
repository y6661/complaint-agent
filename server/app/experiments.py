"""V2 No.014：黄金评测集与策略实验。

数据集划分沿用 Batch 2：train（训练）/ holdout（验证）/ oot（时间外推测试）/ excluded。
本批新增「黄金集」（golden）：
- 只有已冻结、哈希核验通过的数据集可以设为黄金集；设定后不可取消、内容不可改（冻结哈希保证）。
- 黄金集永远不能用来训练：training.submit、evaluation.evaluate 都拒绝把黄金集当训练数据。
- 评测时可以额外在黄金集上打分；同时做泄漏检查：同一文本组、近似重复（SimHash 汉明距离 ≤ 3）、
  同一被举报人出现在训练数据和黄金集里，都会被列出，有泄漏时这次评测的黄金集检查不通过。

策略实验：一次实验绑定一个生命周期对象的一个版本（记录 spec 哈希 = 冻结版本），模式：
- replay  离线回放：读取该版本关联的离线评测（eval_id）或上线检查里写入的回放结果；
- shadow  影子：该版本进入影子之后的线上案件指标（影子版本不影响去向，作为对照基线），附影子规则命中次数；
- ab / canary  灰度对照：按 lifecycle.in_canary 同样的分流方式把案件分成实验组和对照组，分别计算统一指标；
- production  上线后观察：上线后与上线前同样长度窗口的指标对比。
指标全部来自 kpi.compute（统一口径）；有人工结论的样本少于 min_labeled（默认 30）时不下结论，只给数字。
审批：实验完成后由不是创建者、拥有 experiment.approve 的人审批。
上线门槛：rules.json 里 release_requires_experiment=true 时，任何对象转生产前必须有同一版本（spec 哈希一致）的已审批实验。
默认关闭，是否开启需要你决定（开启后所有类型的对象上生产都要先做实验）。
"""
from __future__ import annotations

import datetime as dt
import json

from . import datasets, db, kpi, lifecycle

MODES = {"replay": "离线回放", "shadow": "影子运行", "ab": "A/B 对照", "canary": "灰度", "production": "上线后观察"}
MIN_LABELED = 30

db.add_columns("datasets", {"golden": "INTEGER DEFAULT 0", "golden_by": "TEXT DEFAULT ''", "golden_at": "TEXT DEFAULT ''"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_experiments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, object_id INTEGER, kind TEXT, key TEXT, version INTEGER, spec_sha TEXT, mode TEXT,
  status TEXT, params TEXT DEFAULT '{}', result TEXT DEFAULT '{}', created_by TEXT, created_at TEXT,
  approved_by TEXT DEFAULT '', approved_at TEXT DEFAULT '', note TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_strategy_exp_obj ON strategy_experiments(object_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


# ---------------- 黄金集 ----------------
def is_golden(did: int | None) -> bool:
    r = db.one("SELECT golden FROM datasets WHERE id=?", (did,)) if did else None
    return bool(r and r["golden"])


def mark_golden(did: int, actor: str) -> dict:
    d = datasets.get(did)
    if not d or d["status"] != "frozen":
        raise ValueError("只有已冻结的数据集可以设为黄金集")
    if not datasets.verify(did)["ok"]:
        raise ValueError("数据集内容与冻结哈希不一致，不能设为黄金集")
    if is_golden(did):
        raise ValueError("已经是黄金集")
    db.x("UPDATE datasets SET golden=1, golden_by=?, golden_at=? WHERE id=?", (actor, db.now(), did))
    lifecycle.log(actor, "golden_set", d["name"], d["version"], "mark_golden", None,
                  {"dataset_id": did, "sha256": d["sha256"], "source": d["source"]}, "设为黄金评测集（冻结，永不用于训练）")
    return {**datasets.get(did), "golden": True}


def golden_sets() -> list[dict]:
    return [d for d in datasets.listing() if d.get("golden")]


def _items(did: int, splits: tuple | None = None) -> list[dict]:
    sql = """SELECT i.record_id, i.text_hash, i.split, r.simhash, r.accused_pid FROM dataset_items i
             LEFT JOIN ingest_records r ON r.id=i.record_id WHERE i.dataset_id=?"""
    rows = db.q(sql, (did,))
    return [r for r in rows if not splits or r["split"] in splits]


def leakage(train_did: int, golden_did: int) -> dict:
    """训练数据（train + holdout）与黄金集之间的泄漏。"""
    tr, gd = _items(train_did, ("train", "holdout")), _items(golden_did)
    th = {r["text_hash"] for r in tr}
    same = [r["record_id"] for r in gd if r["text_hash"] in th]
    users = {r["accused_pid"] for r in tr if r["accused_pid"]}
    user_leak = [r["record_id"] for r in gd if r["accused_pid"] and r["accused_pid"] in users]
    ths = [int(r["simhash"], 16) for r in tr if r["simhash"]]
    near = []
    for r in gd:
        if r["simhash"] and r["record_id"] not in same:
            h = int(r["simhash"], 16)
            if any(bin(h ^ x).count("1") <= 3 for x in ths):
                near.append(r["record_id"])
    shared = [r["record_id"] for r in gd if r["record_id"] in {x["record_id"] for x in tr}]
    return {"same_text": len(same), "near_duplicate": len(near), "same_accused": len(user_leak), "same_record": len(shared),
            "ok": not (same or near or user_leak or shared), "examples": {"same_text": same[:10], "near_duplicate": near[:10],
                                                                         "same_accused": user_leak[:10]}}


# ---------------- 策略实验 ----------------
def _entered(o: dict, status: str) -> str:
    r = db.one("""SELECT MAX(at) at FROM change_log WHERE kind=? AND key=? AND version=? AND action LIKE ? AND result='ok'""",
               (o["kind"], o["key"], o["version"], f"%->{status}"))
    return (r or {}).get("at") or o["created_at"]


def _conclude(m: dict) -> dict:
    return {"enough_labels": m["labeled_n"] >= MIN_LABELED,
            "note": "" if m["labeled_n"] >= MIN_LABELED else f"有人工结论的样本 {m['labeled_n']} 条，少于 {MIN_LABELED} 条，不下结论"}


def run(object_id: int, mode: str, actor: str, eval_id: int | None = None, days: int = 30) -> dict:
    o = lifecycle.get(object_id)
    if not o:
        raise ValueError("对象不存在")
    if mode not in MODES:
        raise ValueError("模式只能是：" + "/".join(MODES))
    if o["status"] == "draft":
        raise ValueError("草稿还可以修改，不能做实验；请先提交到测试（冻结版本）")
    result: dict = {"object": {"kind": o["kind"], "key": o["key"], "version": o["version"], "status": o["status"]}}
    if mode == "replay":
        eid = eval_id or (o["spec"] or {}).get("eval_id")
        if eid:
            from . import evaluation
            e = evaluation.get(int(eid))
            if not e:
                raise ValueError("评测记录不存在")
            result["offline"] = {"eval_id": e["id"], "scorer": e["scorer"], "passed": e["passed"], "dataset_sha256": e["dataset_sha256"],
                                 "oot": e["metrics"].get("oot"), "golden": e["metrics"].get("golden"),
                                 "checks": (e["gates"] or {}).get("checks")}
        elif (o["checks"] or {}).get("replay"):
            result["offline"] = {"replay": o["checks"]["replay"]}
        else:
            raise ValueError("这个版本没有关联离线评测（eval_id），也没有回放结果；请先运行离线评测或提交审核触发回放")
    elif mode == "shadow":
        if o["status"] not in ("shadow", "canary", "production", "deprecated"):
            raise ValueError("该版本还没有进入影子运行")
        start = _entered(o, "shadow")
        m = kpi.compute(kpi.rows(start=start), start)
        hits = db.one("SELECT COUNT(*) n FROM rule_hits WHERE rule_id=? AND rule_version=? AND mode='shadow' AND created_at>=?",
                      (o["key"], o["version"], start))["n"] if o["kind"] in ("rule", "rule_tree") else None
        result.update({"since": start, "baseline": m, "shadow_hits": hits, **_conclude(m),
                       "note2": "影子版本不改变案件去向；这里的指标是同期线上基线，影子版本的效果看命中记录和回放"})
    elif mode in ("ab", "canary"):
        if o["status"] != "canary" and not db.one("SELECT 1 FROM change_log WHERE kind=? AND key=? AND version=? AND action LIKE '%->canary'",
                                                  (o["kind"], o["key"], o["version"])):
            raise ValueError("该版本没有进入过灰度，无法做对照")
        start = _entered(o, "canary")
        pctg = o["canary_percent"] or int((o["checks"] or {}).get("canary_percent") or 0) or 10
        rs = kpi.rows(start=start)
        arm = [r for r in rs if lifecycle.in_canary(r["no"], pctg, f"{o['kind']}:{o['key']}")]
        ctl = [r for r in rs if r not in arm]
        ma, mc = kpi.compute(arm), kpi.compute(ctl)
        result.update({"since": start, "percent": pctg, "treatment": ma, "control": mc,
                       "diff": {k: round(ma[k] - mc[k], 4) if isinstance(ma.get(k), (int, float)) and isinstance(mc.get(k), (int, float)) else None
                                for k in ("precision", "recall", "fpr", "high_risk_miss", "human_rate", "llm_rate", "auto_close_rate",
                                          "appeal_overturn", "p95_hours")},
                       **_conclude({"labeled_n": min(ma["labeled_n"], mc["labeled_n"])}),
                       "unit": "案件号（与线上灰度分流一致的哈希）"})
    else:
        if o["status"] not in ("production", "deprecated"):
            raise ValueError("该版本没有上线过")
        start = _entered(o, "production")
        t0 = dt.datetime.strptime(start[:19], "%Y-%m-%d %H:%M:%S")
        before = (t0 - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        after_end = (t0 + dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        mb, ma = kpi.compute(kpi.rows(start=before, end=start), before, start), kpi.compute(kpi.rows(start=start, end=after_end), start, after_end)
        result.update({"released_at": start, "before": mb, "after": ma, **_conclude({"labeled_n": min(mb["labeled_n"], ma["labeled_n"])})})
    eid = db.x("""INSERT INTO strategy_experiments(object_id,kind,key,version,spec_sha,mode,status,params,result,created_by,created_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (o["id"], o["kind"], o["key"], o["version"], o["spec_sha256"], mode, "done",
                json.dumps({"eval_id": eval_id, "days": days}), json.dumps(result, ensure_ascii=False, default=str), actor, db.now()))
    lifecycle.log(actor, o["kind"], o["key"], o["version"], f"experiment:{mode}", None, {"experiment_id": eid}, "策略实验")
    return get(eid)


def get(eid: int) -> dict | None:
    r = db.one("SELECT * FROM strategy_experiments WHERE id=?", (eid,))
    if r:
        r["params"], r["result"] = json.loads(r["params"] or "{}"), json.loads(r["result"] or "{}")
        o = lifecycle.get(r["object_id"])
        r["frozen_ok"] = bool(o and o["spec_sha256"] == r["spec_sha"])
    return r


def listing(object_id: int | None = None) -> list[dict]:
    rows = db.q("SELECT id FROM strategy_experiments" + (" WHERE object_id=?" if object_id else "") + " ORDER BY id DESC LIMIT 200",
                (object_id,) if object_id else ())
    return [get(r["id"]) for r in rows]


def approve(eid: int, actor: str, can, approve_: bool = True, note: str = "") -> dict:
    e = get(eid)
    if not e:
        raise ValueError("实验不存在")
    if not can("experiment.approve"):
        raise PermissionError("需要权限 experiment.approve")
    if actor == e["created_by"]:
        raise PermissionError("职责分离：实验创建者不能审批自己的实验")
    if e["status"] != "done":
        raise ValueError("该实验已审批过")
    if not e["frozen_ok"]:
        raise ValueError("对象内容已和实验时不一致，实验作废")
    st = "approved" if approve_ else "rejected"
    db.x("UPDATE strategy_experiments SET status=?, approved_by=?, approved_at=?, note=? WHERE id=? AND status='done'",
         (st, actor, db.now(), note[:300], eid))
    lifecycle.log(actor, e["kind"], e["key"], e["version"], f"experiment:{st}", None, {"experiment_id": eid}, note)
    return get(eid)


def _release_check(o: dict) -> list[str]:
    if o.get("_to") != "production":
        return []
    from . import rules
    ok = [e for e in listing(o["id"]) if e["status"] == "approved" and e["spec_sha"] == o["spec_sha256"]]
    db.x("UPDATE gov_objects SET checks=? WHERE id=?",
         (json.dumps({**(lifecycle.get(o["id"])["checks"] or {}), "approved_experiments": [e["id"] for e in ok]}, ensure_ascii=False), o["id"]))
    if rules.load_cfg().get("release_requires_experiment") is True and not ok:
        return ["上线前必须有同一版本的已审批实验（冻结版本 + 评估结果 + 审批记录）"]
    return []


lifecycle.register_check("*", _release_check)

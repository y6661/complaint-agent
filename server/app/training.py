"""V2 No.007：训练任务与模型生命周期。

训练任务（training_jobs）：在后台选「已冻结数据集 + 算法组件 + 对照评测」提交，系统依次
校验数据集 → 训练（train 划分，holdout 校准阈值）→ 时间外评测（oot）→ 登记模型版本，每步写日志。
训练只复用已有组件：evaluation.evaluate（Batch 2 的训练 + 评测）和 ml.save_model（模型注册表、制品哈希清单）。

模型生命周期（lifecycle kind=model，key = 模型名，如 content）：
  训练 → 评测 → 登记（任务自动完成，生成草稿并转「测试」）→ 审核 → 影子 → 审批 → 灰度 → 生产
- 训练、审核提交需要 model.train / model.manage；审批 release.approve；生产发布 release.production + 二次验证（职责分离）。
- 进灰度 / 生产前检查：评测必须通过门槛、不能是合成数据、模型版本仍在注册表里、特征版本与当前一致。
- 状态同步（钩子）：生产 → ml.set_status(active)（它本身还会拒绝合成数据训练的版本，并在 staging/production
  要求批准的制品清单）；暂停 → 退回 shadow；恢复 / 回滚 → 重新 active。
- 训练出来永远先是影子（ml 注册表 status=shadow），训练 ≠ 上线。
"""
from __future__ import annotations

import json
import threading
import traceback

from . import datasets, db, evaluation, featurereg, lifecycle, ml

ALGOS = {"content_lr": {"title": "字符 n-gram TF-IDF + 逻辑回归（纯 Python，回滚基线）", "model": "content", "registrable": True},
         "content_sk": {"title": "scikit-learn 内容模型（需安装 requirements-ml.txt）", "model": "content", "registrable": True},
         "majority": {"title": "常数基线（只评测，不登记）", "model": None, "registrable": False}}

SCHEMA = """
CREATE TABLE IF NOT EXISTS training_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, algo TEXT, model_name TEXT, dataset_id INTEGER, baseline_eval_id INTEGER,
  params TEXT DEFAULT '{}', status TEXT DEFAULT 'queued', logs TEXT DEFAULT '[]', eval_id INTEGER, ml_version TEXT,
  gov_id INTEGER, error TEXT DEFAULT '', created_by TEXT, created_at TEXT, finished_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

_lock = threading.Lock()


def _row(r):
    if r:
        r["params"], r["logs"] = json.loads(r["params"] or "{}"), json.loads(r["logs"] or "[]")
    return r


def get(jid: int) -> dict | None:
    return _row(db.one("SELECT * FROM training_jobs WHERE id=?", (jid,)))


def listing(limit: int = 100) -> list[dict]:
    return [_row(r) for r in db.q("SELECT * FROM training_jobs ORDER BY id DESC LIMIT ?", (limit,))]


def _log(jid: int, msg: str):
    j = get(jid)
    logs = j["logs"] + [{"at": db.now(), "msg": msg}]
    db.x("UPDATE training_jobs SET logs=? WHERE id=?", (json.dumps(logs, ensure_ascii=False), jid))


def submit(algo: str, dataset_id: int, actor: str, baseline_eval_id: int | None = None, gates: dict | None = None,
           note: str = "", wait: bool = False) -> dict:
    if algo not in ALGOS:
        raise ValueError(f"算法只能是 {'/'.join(ALGOS)}")
    if algo not in evaluation.available():
        raise ValueError(f"算法 {algo} 在本机不可用（缺少可选依赖）")
    d = datasets.get(dataset_id)
    if not d or d["status"] != "frozen":
        raise ValueError("只能用已冻结的数据集训练")
    from . import experiments
    if experiments.is_golden(dataset_id):
        raise ValueError("黄金评测集永远不能用于训练（V2 No.014）")
    jid = db.x("""INSERT INTO training_jobs(algo,model_name,dataset_id,baseline_eval_id,params,status,created_by,created_at)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (algo, ALGOS[algo]["model"] or "", dataset_id, baseline_eval_id,
                json.dumps({"gates": gates or {}, "note": note[:300], "feature_version": featurereg.VERSION}, ensure_ascii=False),
                "queued", actor, db.now()))
    t = threading.Thread(target=_run, args=(jid,), daemon=True, name=f"train-{jid}")
    t.start()
    if wait:
        t.join()
    return get(jid)


def _run(jid: int):
    with _lock:  # 一次只跑一个训练任务
        j = get(jid)
        db.x("UPDATE training_jobs SET status='running' WHERE id=?", (jid,))
        try:
            d = datasets.get(j["dataset_id"])
            ver = datasets.verify(j["dataset_id"])
            if not ver["ok"]:
                raise ValueError("数据集内容与冻结哈希不一致")
            _log(jid, f"数据集 {d['name']} v{d['version']}（{d['source']}）哈希校验通过，划分 {json.dumps(d['stats'].get('splits', {}), ensure_ascii=False)}")
            if d["source"] != "verified_real":
                _log(jid, "注意：合成数据集，只能做工程验证；登记的模型版本标记为 synthetic_only，不能上线")
            _log(jid, f"开始训练与评测：{ALGOS[j['algo']]['title']}")
            e = evaluation.evaluate(j["dataset_id"], j["algo"], j["created_by"], j["baseline_eval_id"], j["params"].get("gates"))
            o = e["metrics"]["oot"]
            _log(jid, f"评测 #{e['id']}：oot {o['n']} 条，AUC {o['auc']}，精确率 {o['precision']}，召回率 {o['recall']}，ECE {o['ece']}；"
                      f"门槛{'通过' if e['passed'] else '未通过'}")
            db.x("UPDATE training_jobs SET eval_id=? WHERE id=?", (e["id"], jid))
            if not ALGOS[j["algo"]]["registrable"]:
                _log(jid, "该算法只用于对照，不登记模型")
            else:
                meta = evaluation.manifest_block(e["id"])
                meta.update(algo=j["algo"], feature_version=featurereg.VERSION, training_job=jid)
                mver = ml.save_model(j["model_name"], e["_model"].model, meta)
                _log(jid, f"已登记模型 {j['model_name']} 版本 {mver}（状态：影子）")
                o2 = lifecycle.create("model", j["model_name"], {"ml_version": mver, "eval_id": e["id"], "dataset_id": j["dataset_id"],
                                                                 "algo": j["algo"], "threshold": e["threshold"],
                                                                 "synthetic_only": meta["synthetic_only"],
                                                                 "feature_version": featurereg.VERSION, "training_job": jid},
                                      j["created_by"], f"训练任务 #{jid}")
                lifecycle.transition(o2["id"], "testing", j["created_by"], reason="训练与评测完成")
                db.x("UPDATE training_jobs SET ml_version=?, gov_id=? WHERE id=?", (mver, o2["id"], jid))
                _log(jid, f"已生成生命周期对象 #{o2['id']}（测试中），后续审核 / 审批 / 发布在「版本与发布」操作")
            db.x("UPDATE training_jobs SET status='succeeded', finished_at=? WHERE id=?", (db.now(), jid))
        except Exception as ex:  # noqa: BLE001
            _log(jid, "失败：" + str(ex)[:300])
            db.x("UPDATE training_jobs SET status='failed', error=?, finished_at=? WHERE id=?",
                 (traceback.format_exc()[-1500:], db.now(), jid))


# ---------------- 生命周期：校验、检查、状态同步 ----------------
def validate(spec: dict, key: str = ""):
    if not spec.get("ml_version"):
        raise ValueError("模型对象必须指向注册表里的版本 ml_version")
    m = (ml.registry()["models"].get(key) or {}) if key else {}
    if key and not any(v["version"] == spec["ml_version"] for v in m.get("versions", [])):
        raise ValueError(f"注册表里没有模型 {key} 的版本 {spec['ml_version']}")


def _check(o: dict) -> list[str]:
    errs = []
    if o.get("_to") in ("canary", "production"):
        e = evaluation.get(o["spec"].get("eval_id"))
        if not e:
            errs.append("缺少评测记录")
        elif not e["passed"]:
            errs.append(f"评测 #{e['id']} 未通过门槛")
        if o["spec"].get("synthetic_only", True):
            errs.append("合成数据训练的模型只能影子运行，不能灰度或上线")
        if o["spec"].get("feature_version") not in (None, featurereg.VERSION):
            errs.append(f"特征版本已从 {o['spec']['feature_version']} 变为 {featurereg.VERSION}，需要重新训练评测")
    return errs


def _hook(o: dict, frm: str, to: str, actor: str):
    name, ver = o["key"], o["spec"]["ml_version"]
    if to in ("production", "resume"):
        ml.set_status(name, ver, "active", actor, f"生命周期 {frm}→{to}")
    elif to == "pause":
        ml.set_status(name, ver, "shadow", actor, "生命周期暂停：退回影子")
    elif to in ("archived",):
        ml.set_status(name, ver, "retired", actor, "生命周期归档")


lifecycle.register_validator("model", validate)
lifecycle.register_check("model", _check)
lifecycle.register_hook("model", _hook)

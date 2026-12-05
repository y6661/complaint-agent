"""V2 No.016 / No.005 / No.007：统一版本生命周期、审批、灰度、回滚与变更审计。

所有可配置的治理对象（规则、条件树规则、模型、Prompt、知识库配置、工作流、融合矩阵、处罚矩阵、初筛配置、
衍生特征、接口配置……）都用同一套版本管理：

    draft → testing → review → shadow → canary → production → deprecated → archived

- 每个 (kind, key) 可以有多个版本；同一时刻最多一个 production、一个 canary。
- review → shadow 是「审批」，canary → production 是「生产发布」：都要求操作者不是该版本的创建者（职责分离），
  且分别需要 release.approve / release.production 权限点。生产发布、回滚由接口层要求二次验证。
- 进入 review 和 production 之前运行该类对象登记的自动检查（CHECKS），不通过不能前进。
- 新版本转 production 时，旧 production 自动转 deprecated；rollback 把最近的 deprecated 版本恢复为 production。
- 单个对象可以暂停（paused）：暂停后 resolve() 不返回它，调用方退回内置默认 / 基线。
- 创建版本时保存依赖快照（depends_on 里每个对象当时的 production 版本号）。
- 每一次变更都写 change_log：操作者、时间、对象、前后状态与内容、原因、关联工单、审批记录。

注意：本模块只管理版本和状态。某类对象的 production 版本是否真正影响线上行为，由该类对象的消费方决定，
并且所有处罚仍必须经过 review.gate（安全闸门）。影子版本永远不参与正式处罚。
"""
from __future__ import annotations

import hashlib
import json

from . import db

STATES = ("draft", "testing", "review", "shadow", "canary", "production", "deprecated", "archived")
TRANSITIONS = {
    "draft": {"testing", "archived"},
    "testing": {"review", "draft", "archived"},
    "review": {"shadow", "draft"},
    "shadow": {"canary", "draft", "archived"},
    "canary": {"production", "shadow"},
    "production": {"deprecated"},
    "deprecated": {"production", "archived"},
    "archived": set(),
}
# 审批点：进入影子前审核（No.016 Review）、影子转灰度前审批（No.005 Shadow→Approval→Canary）、上生产需生产发布权
APPROVAL = {("review", "shadow"): "release.approve", ("shadow", "canary"): "release.approve",
            ("canary", "production"): "release.production",
            ("deprecated", "production"): "release.production"}
STATE_CN = {"draft": "草稿", "testing": "测试中", "review": "待审批", "shadow": "影子运行", "canary": "灰度",
            "production": "生产", "deprecated": "已替换", "archived": "已归档"}

# kind → 允许创建/提交该类对象的权限点（在 release.submit 之外还要满足）
KINDS = {
    "rule": "rules.edit", "rule_tree": "rules.edit", "triage": "rules.edit", "derived_feature": "rules.edit",
    "workflow": "rules.edit", "fusion_matrix": "rules.edit", "penalty_matrix": "system.config",
    "model": "model.manage", "prompt": "model.manage", "llm_model": "model.manage", "llm_dispatch": "model.manage",
    "kb_config": "kb.edit",
    "capability_config": "capability.manage", "golden_set": "model.manage", "experiment": "experiment.run",
    "review_policy": "review.policy",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS gov_objects (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, key TEXT, version INTEGER, status TEXT DEFAULT 'draft',
  paused INTEGER DEFAULT 0, canary_percent INTEGER DEFAULT 0, spec TEXT, spec_sha256 TEXT, deps TEXT DEFAULT '{}',
  checks TEXT DEFAULT '{}', created_by TEXT, created_at TEXT, updated_at TEXT, note TEXT DEFAULT '',
  UNIQUE(kind, key, version)
);
CREATE INDEX IF NOT EXISTS idx_gov_obj ON gov_objects(kind, key, status);
CREATE TABLE IF NOT EXISTS gov_approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, object_id INTEGER, from_status TEXT, to_status TEXT, approver TEXT,
  creator TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS change_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT, at TEXT, kind TEXT, key TEXT, version INTEGER, action TEXT,
  before TEXT, after TEXT, reason TEXT DEFAULT '', ticket TEXT DEFAULT '', approval_id INTEGER, result TEXT DEFAULT 'ok'
);
CREATE INDEX IF NOT EXISTS idx_change_obj ON change_log(kind, key);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

# kind → [检查函数(obj) -> 错误列表]；进入 review、canary、production 前运行（obj["_to"] 是目标状态）
CHECKS: dict[str, list] = {}
# kind → 规格校验函数(spec, key) -> None（不合法抛 ValueError）；创建和修改草稿时运行
VALIDATORS: dict = {}


# kind → [钩子(obj, frm, to, actor)]：状态真正改变前调用（to 也可能是 pause / resume）。
# 钩子负责把生命周期状态同步到具体系统（如模型注册表切 active）；抛 ValueError 则本次变更不生效。
HOOKS: dict[str, list] = {}


def register_check(kind: str, fn):
    CHECKS.setdefault(kind, []).append(fn)


def register_hook(kind: str, fn):
    HOOKS.setdefault(kind, []).append(fn)


def _hooks(o: dict, frm: str, to: str, actor: str):
    for fn in HOOKS.get(o["kind"], []):
        fn(o, frm, to, actor)


def register_validator(kind: str, fn):
    VALIDATORS[kind] = fn


def _sha(spec) -> str:
    return hashlib.sha256(json.dumps(spec, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _row(r: dict | None) -> dict | None:
    if r:
        for k in ("spec", "deps", "checks"):
            r[k] = json.loads(r[k] or "{}")
        r["paused"] = bool(r["paused"])
    return r


def get(oid: int) -> dict | None:
    return _row(db.one("SELECT * FROM gov_objects WHERE id=?", (oid,)))


def log(actor: str, kind: str, key: str, version, action: str, before=None, after=None, reason: str = "",
        ticket: str = "", approval_id: int | None = None, result: str = "ok"):
    db.x("""INSERT INTO change_log(actor,at,kind,key,version,action,before,after,reason,ticket,approval_id,result)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
         (actor, db.now(), kind, key, version, action, json.dumps(before, ensure_ascii=False, default=str),
          json.dumps(after, ensure_ascii=False, default=str), reason[:500], ticket[:80], approval_id, result))


def changes(kind: str = "", key: str = "", limit: int = 200) -> list[dict]:
    sql, args = "SELECT * FROM change_log", []
    conds = []
    if kind:
        conds.append("kind=?")
        args.append(kind)
    if key:
        conds.append("key=?")
        args.append(key)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    rows = db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
    for r in rows:
        r["before"], r["after"] = json.loads(r["before"] or "null"), json.loads(r["after"] or "null")
    return rows


def _check_kind(kind: str):
    if kind not in KINDS:
        raise ValueError(f"未知对象类型 {kind}")


def create(kind: str, key: str, spec: dict, actor: str, reason: str = "", depends_on: list | None = None) -> dict:
    """新建一个草稿版本（版本号自增）。depends_on: [(kind, key), ...]，保存它们当前的 production 版本号。"""
    _check_kind(kind)
    key = (key or "").strip()
    if not key or len(key) > 80:
        raise ValueError("对象标识不能为空，且不超过 80 个字符")
    if not isinstance(spec, dict):
        raise ValueError("规格必须是 JSON 对象")
    if kind in VALIDATORS:
        VALIDATORS[kind](spec, key)
    deps = {}
    for dk, dkey in depends_on or []:
        p = active(dk, dkey)
        deps[f"{dk}:{dkey}"] = p["version"] if p else None
    with db.transaction():
        ver = (db.one("SELECT MAX(version) v FROM gov_objects WHERE kind=? AND key=?", (kind, key))["v"] or 0) + 1
        oid = db.x("""INSERT INTO gov_objects(kind,key,version,status,spec,spec_sha256,deps,created_by,created_at,updated_at,note)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                   (kind, key, ver, "draft", json.dumps(spec, ensure_ascii=False), _sha(spec), json.dumps(deps),
                    actor, db.now(), db.now(), reason[:500]))
        log(actor, kind, key, ver, "create", None, {"status": "draft", "spec": spec, "deps": deps}, reason)
    return get(oid)


def update_draft(oid: int, spec: dict, actor: str, reason: str = "") -> dict:
    o = get(oid)
    if not o:
        raise ValueError("对象不存在")
    if o["status"] != "draft":
        raise ValueError("只有草稿可以修改；其他状态请新建版本")
    if o["kind"] in VALIDATORS:
        VALIDATORS[o["kind"]](spec, o["key"])
    with db.transaction():
        db.x("UPDATE gov_objects SET spec=?, spec_sha256=?, updated_at=? WHERE id=? AND status='draft'",
             (json.dumps(spec, ensure_ascii=False), _sha(spec), db.now(), oid))
        log(actor, o["kind"], o["key"], o["version"], "edit_draft", o["spec"], spec, reason)
    return get(oid)


def run_checks(o: dict) -> list[str]:
    errs = []
    if o["kind"] in VALIDATORS:
        try:
            VALIDATORS[o["kind"]](o["spec"], o["key"])
        except ValueError as e:
            errs.append(str(e))
    for fn in CHECKS.get(o["kind"], []) + CHECKS.get("*", []):   # "*"：对所有类型生效的检查（V2 No.014 上线前实验记录）
        errs.extend(fn(o) or [])
    return errs


def transition(oid: int, to: str, actor: str, can=lambda perm: False, reason: str = "", ticket: str = "",
               canary_percent: int = 0) -> dict:
    """状态流转。can(perm) 由接口层传入，判断当前操作者是否拥有某权限点。"""
    o = get(oid)
    if not o:
        raise ValueError("对象不存在")
    frm = o["status"]
    if to not in TRANSITIONS.get(frm, set()):
        raise ValueError(f"不能从「{STATE_CN.get(frm, frm)}」转到「{STATE_CN.get(to, to)}」")
    need = APPROVAL.get((frm, to))
    if need:
        if not can(need):
            raise PermissionError(f"需要权限 {need}")
        if actor == o["created_by"]:
            raise PermissionError("职责分离：创建者不能审批或发布自己创建的版本")
    if to in ("review", "canary", "production"):
        errs = run_checks(dict(o, _to=to, _from=frm, _actor=actor, _can_production=bool(can("release.production"))))
        if errs:
            log(actor, o["kind"], o["key"], o["version"], f"{frm}->{to}", {"status": frm}, {"errors": errs}, reason, ticket,
                result="rejected")
            raise ValueError("自动检查未通过：" + "；".join(errs))
    if to == "canary":
        canary_percent = int(canary_percent)
        if not 1 <= canary_percent <= 50:
            raise ValueError("灰度比例须在 1–50% 之间")
    try:
        _hooks(o, frm, to, actor)
    except ValueError as e:
        log(actor, o["kind"], o["key"], o["version"], f"{frm}->{to}", {"status": frm}, {"error": str(e)}, reason, ticket,
            result="rejected")
        raise
    with db.transaction():
        approval_id = None
        if need:
            approval_id = db.x("""INSERT INTO gov_approvals(object_id,from_status,to_status,approver,creator,note,created_at)
                                  VALUES(?,?,?,?,?,?,?)""", (oid, frm, to, actor, o["created_by"], reason[:300], db.now()))
        if to == "canary":
            for r in db.q("SELECT id FROM gov_objects WHERE kind=? AND key=? AND status='canary' AND id!=?", (o["kind"], o["key"], oid)):
                db.x("UPDATE gov_objects SET status='shadow', canary_percent=0, updated_at=? WHERE id=?", (db.now(), r["id"]))
        if to == "production":
            for r in db.q("SELECT id,version FROM gov_objects WHERE kind=? AND key=? AND status='production' AND id!=?",
                          (o["kind"], o["key"], oid)):
                db.x("UPDATE gov_objects SET status='deprecated', paused=0, updated_at=? WHERE id=?", (db.now(), r["id"]))
                log(actor, o["kind"], o["key"], r["version"], "production->deprecated", {"status": "production"},
                    {"status": "deprecated", "replaced_by": o["version"]}, reason, ticket, approval_id)
        fresh = (get(oid) or o)["checks"]  # 检查函数可能把回放 / 冲突结果写进了 checks，保留它们
        db.x("UPDATE gov_objects SET status=?, canary_percent=?, paused=0, checks=?, updated_at=? WHERE id=?",
             (to, canary_percent if to == "canary" else 0,
              json.dumps({**fresh, "at": db.now(), "ok": True}, ensure_ascii=False) if to in ("review", "canary", "production")
              else json.dumps(fresh, ensure_ascii=False), db.now(), oid))
        log(actor, o["kind"], o["key"], o["version"], f"{frm}->{to}", {"status": frm},
            {"status": to, "canary_percent": canary_percent if to == "canary" else 0}, reason, ticket, approval_id)
    return get(oid)


def rollback(kind: str, key: str, actor: str, can=lambda perm: False, reason: str = "") -> dict:
    """恢复上一个稳定版本：当前 production → deprecated，最近一次被替换的版本 → production。"""
    if not can("release.production"):
        raise PermissionError("需要权限 release.production")
    prev = db.one("""SELECT id FROM gov_objects WHERE kind=? AND key=? AND status='deprecated' ORDER BY updated_at DESC, id DESC
                     LIMIT 1""", (kind, key))
    if not prev:
        raise ValueError("没有可回滚的稳定版本")
    cur = active(kind, key, include_paused=True)
    _hooks(get(prev["id"]), "deprecated", "production", actor)
    with db.transaction():
        if cur:
            db.x("UPDATE gov_objects SET status='deprecated', paused=0, updated_at=? WHERE id=?", (db.now(), cur["id"]))
        db.x("UPDATE gov_objects SET status='production', paused=0, updated_at=? WHERE id=?", (db.now(), prev["id"]))
        p = get(prev["id"])
        log(actor, kind, key, p["version"], "rollback", {"production": cur["version"] if cur else None},
            {"production": p["version"], "release_gate": "紧急回滚不经过八项发布校验和实验门禁（已审计豁免）"},
            reason or "回滚到上一个稳定版本")
    return get(prev["id"])


def pause(kind: str, key: str, paused: bool, actor: str, reason: str = "") -> dict:
    """单个对象暂停 / 恢复。暂停后 resolve() 不返回生产版本，调用方回到内置默认。"""
    cur = active(kind, key, include_paused=True)
    if not cur:
        raise ValueError("没有生产版本可暂停")
    _hooks(cur, "production", "pause" if paused else "resume", actor)
    db.x("UPDATE gov_objects SET paused=?, updated_at=? WHERE id=?", (int(paused), db.now(), cur["id"]))
    log(actor, kind, key, cur["version"], "pause" if paused else "resume", {"paused": cur["paused"]},
        {"paused": paused, "release_gate": "安全暂停 / 恢复不经过发布门禁（已审计豁免）"}, reason)
    return get(cur["id"])


def active(kind: str, key: str, include_paused: bool = False) -> dict | None:
    o = _row(db.one("SELECT * FROM gov_objects WHERE kind=? AND key=? AND status='production'", (kind, key)))
    return o if o and (include_paused or not o["paused"]) else None


def canary(kind: str, key: str) -> dict | None:
    return _row(db.one("SELECT * FROM gov_objects WHERE kind=? AND key=? AND status='canary'", (kind, key)))


def in_canary(unit: str, percent: int, salt: str = "") -> bool:
    return int(hashlib.sha1(f"{salt}|{unit}".encode()).hexdigest(), 16) % 100 < percent


def resolve(kind: str, key: str, unit: str = "") -> dict | None:
    """线上取用：灰度版本按 unit（案件号、用户等）稳定分流，其余走生产版本；都没有返回 None。"""
    c = canary(kind, key)
    if c and unit and in_canary(unit, c["canary_percent"], f"{kind}:{key}"):
        return c
    return active(kind, key)


def shadows(kind: str, key: str = "") -> list[dict]:
    sql = "SELECT * FROM gov_objects WHERE kind=? AND status IN ('shadow','canary')"
    args: tuple = (kind,)
    if key:
        sql, args = sql + " AND key=?", (kind, key)
    return [_row(r) for r in db.q(sql, args)]


def listing(kind: str = "", status: str = "") -> list[dict]:
    sql, args, conds = "SELECT * FROM gov_objects", [], []
    if kind:
        conds.append("kind=?")
        args.append(kind)
    if status:
        conds.append("status=?")
        args.append(status)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return [_row(r) for r in db.q(sql + " ORDER BY kind, key, version DESC LIMIT 500", tuple(args))]


def history(kind: str, key: str) -> list[dict]:
    return [_row(r) for r in db.q("SELECT * FROM gov_objects WHERE kind=? AND key=? ORDER BY version DESC", (kind, key))]


def approvals(oid: int) -> list[dict]:
    return db.q("SELECT * FROM gov_approvals WHERE object_id=? ORDER BY id", (oid,))


from . import releasegate  # noqa: E402,F401  八项发布校验（注册为对所有类型生效的生产发布检查）

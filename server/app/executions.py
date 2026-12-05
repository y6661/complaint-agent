"""处罚执行的事务一致性（V0.8）：幂等键、执行日志、异常恢复、补偿。

每次执行处罚都开一条 executions 记录：
- idem_key = 案件 + 规则 + 处罚 + 内容版本哈希。同一个键已经 done 的，不会再执行第二次（防重复处罚）。
- 每做一步副作用（隐藏内容、写违规记录、改账号状态）先记进 steps，再做。
- 正常结束 → done。中途出错 → 立即补偿（按 steps 逆序撤销），案件转人工，状态 compensated。
- 进程崩溃留下的 started 记录 / 卡在 executing 的案件：recover() 在启动和定时任务里扫描，补偿后转人工。
因此服务中断、数据库异常都不会留下「处罚了一半、又查不到」的状态：要么完整执行，要么完整撤销并留痕。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS executions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, idem_key TEXT UNIQUE, kind TEXT, actor TEXT,
  status TEXT DEFAULT 'started', steps TEXT DEFAULT '[]', error TEXT DEFAULT '', created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_exec_case ON executions(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


class Duplicate(Exception):
    pass


_CASE_LOCKS = tuple(threading.RLock() for _ in range(64))


def case_lock(case_id: int):
    return _CASE_LOCKS[case_id % len(_CASE_LOCKS)]


def key(case: dict, rule_id: str, penalty: str, kind: str = "execute") -> str:
    return hashlib.sha1(f"{kind}|{case['id']}|{rule_id}|{penalty}|{case.get('content_hash', '')}".encode()).hexdigest()[:24]


class Execution:
    def __init__(self, case_id: int, idem_key: str, kind: str, actor: str):
        old = db.one("SELECT * FROM executions WHERE idem_key=?", (idem_key,))
        if old and old["status"] != "compensated":
            raise Duplicate("同一执行已完成或仍待恢复")
        if old:  # 之前失败/补偿过的，重新开始一次
            db.x("UPDATE executions SET status='started', steps='[]', error='', actor=?, updated_at=? WHERE id=?",
                 (actor, db.now(), old["id"]))
            self.id = old["id"]
        else:
            self.id = db.x("INSERT INTO executions(case_id,idem_key,kind,actor,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           (case_id, idem_key, kind, actor, db.now(), db.now()))
        self.case_id, self.steps = case_id, []

    def step(self, name: str, **data):
        """在执行副作用之前调用：先记账，后动手。"""
        self.steps.append({"step": name, **data, "at": db.now()})
        db.x("UPDATE executions SET steps=?, updated_at=? WHERE id=?", (json.dumps(self.steps, ensure_ascii=False), db.now(), self.id))

    def done(self):
        db.x("UPDATE executions SET status='done', updated_at=? WHERE id=?", (db.now(), self.id))

    def fail(self, err: str):
        compensate(self.id, err)


def compensate(exec_id: int, err: str = "") -> list[str]:
    row = db.one("SELECT case_id FROM executions WHERE id=?", (exec_id,))
    if not row:
        return []
    with case_lock(row["case_id"]):
        return _compensate(exec_id, err)


def _compensate(exec_id: int, err: str) -> list[str]:
    """撤销源记录之后再重算派生状态；失败步骤留待重试。"""
    from . import community as cm
    from . import rules
    e = db.one("SELECT * FROM executions WHERE id=?", (exec_id,))
    if not e or e["status"] not in ("started", "compensation_pending"):
        return []
    if not db.xc("UPDATE executions SET status='compensating', updated_at=? WHERE id=? AND status=?",
                 (db.now(), exec_id, e["status"])):
        return []
    undone = []
    failed = []
    steps = json.loads(e["steps"] or "[]")
    order = sorted(range(len(steps)), key=lambda i: {"violation": 0, "hide": 1, "recompute": 2}.get(steps[i]["step"], 3))
    for i in order:
        s = steps[i]
        if s.get("compensated"):
            continue
        try:
            if s["step"] == "hide" and not s.get("was_hidden"):
                case = rules.get_case(e["case_id"]) or {}
                protected = (case.get("actions") or {}).get("protect_hidden", [])
                if s["content_id"] not in protected and not rules._hidden_by_other_cases(s["content_id"], e["case_id"]):
                    cm.unhide_content(s["content_id"])
                    undone.append(f"恢复内容 {s['content_id']}")
            elif s["step"] == "violation":
                db.x("UPDATE c_violations SET revoked=1 WHERE case_id=?", (e["case_id"],))
                undone.append("撤销违规记录")
            elif s["step"] == "recompute":
                if "violation" in failed:
                    failed.append("recompute")
                    continue
                c = rules.get_case(e["case_id"])
                if c:
                    rules.recompute_user(c["accused"], "system")
                    undone.append("重算账号状态")
            s["compensated"] = True
            db.x("UPDATE executions SET steps=?, updated_at=? WHERE id=?",
                 (json.dumps(steps, ensure_ascii=False), db.now(), exec_id))
        except Exception:
            s.pop("compensated", None)
            failed.append(s["step"])
    c = rules.get_case(e["case_id"])
    if c and c["status"] in ("executing", "executed"):
        if failed:
            rules.update_case(e["case_id"], status="executing", route_reason="执行补偿未完成，等待恢复")
        else:
            actions = {k: v for k, v in c["actions"].items() if k not in {"hidden", "violation_id", "execution_id"}}
            rules.update_case(e["case_id"], status="pending_review", decided_by="", actions=actions,
                              route_reason="执行中断已回滚，转人工")
    rules.audit(e["case_id"], "system", "执行失败补偿",
                {"undone": undone, "failed_steps": failed, "execution": exec_id})
    status = "compensation_pending" if failed else "compensated"
    db.x("UPDATE executions SET status=?, error=?, updated_at=? WHERE id=?",
         (status, "、".join(failed) if failed else err[:500], db.now(), exec_id))
    return undone


def recover(stale_minutes: int = 10) -> dict:
    """扫描崩溃遗留：started 超时的执行 → 补偿；卡在 executing 但没有执行记录的案件 → 转人工。"""
    from . import rules
    cut = (dt.datetime.now() - dt.timedelta(minutes=stale_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    out = {"compensated": [], "compensation_pending": [], "unstuck": []}
    for e in db.q("""SELECT id, case_id FROM executions
                     WHERE status='compensation_pending' OR (status IN ('started','compensating') AND updated_at<?)""", (cut,)):
        with case_lock(e["case_id"]):
            db.xc("UPDATE executions SET status='compensation_pending' WHERE id=? AND status='compensating' AND updated_at<?",
                  (e["id"], cut))
            _compensate(e["id"], "执行超时或补偿未完成")
            state = db.one("SELECT status FROM executions WHERE id=?", (e["id"],))["status"]
            if state in ("compensated", "compensation_pending"):
                out[state].append(e["case_id"])
    for c in db.q("SELECT id FROM cases WHERE status='executing' AND updated_at<?", (cut,)):
        with case_lock(c["id"]):
            if (not db.one("SELECT id FROM executions WHERE case_id=? AND status IN ('started','done','compensating','compensation_pending')", (c["id"],))
                    and rules.claim(c["id"], ("executing",), "pending_review")):
                rules.update_case(c["id"], route_reason="执行状态异常（无执行记录），转人工核对")
                rules.audit(c["id"], "system", "执行状态恢复", {"reason": "卡在 executing"})
                out["unstuck"].append(c["id"])
    return out


def of_case(case_id: int) -> list[dict]:
    rows = db.q("SELECT * FROM executions WHERE case_id=? ORDER BY id", (case_id,))
    for r in rows:
        r["steps"] = json.loads(r["steps"] or "[]")
    return rows

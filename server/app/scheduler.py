"""后台定时任务（Aris 2026-12-06 决策 4、5、7）。服务启动时开一个守护线程，每分钟看一次：

- dr_backup：运维参数 dr_schedule.enabled 为 true 时，距上次备份超过 interval_minutes 就做全量备份；
  dr_offsite 已配置好时接着写异地加密副本。默认关闭（模型目录较大，开不开由管理员决定）。
- sla_sweep：每 5 分钟扫一次待审队列，超时的案件写「SLA 超时升级」审计。只告警和升级，不处罚、不改状态。
- alerts：每 5 分钟比较一次告警状态，按通道配置外发（默认不启用，不发任何请求）。
- case_sweep：独立线程每分钟清理补证与临时保护，服务空闲也会启动。
每次执行记录在 scheduler_runs。环境变量 SCHEDULER_ENABLED=0 可整体关闭（测试环境用）。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time

from . import config, db

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduler_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT, ok INTEGER, detail TEXT, started_at TEXT, seconds REAL
);
CREATE INDEX IF NOT EXISTS idx_scheduler_task ON scheduler_runs(task, id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()

log = logging.getLogger("scheduler")
_started = threading.Event()
_start_lock = threading.Lock()
EVERY = {"sla_sweep": 5, "alerts": 5, "outbox": 1}


def _last(task: str):
    return db.one("SELECT * FROM scheduler_runs WHERE task=? ORDER BY id DESC LIMIT 1", (task,))


def _due(task: str, minutes: float) -> bool:
    r = _last(task)
    if not r:
        return True
    return dt.datetime.now() - dt.datetime.strptime(r["started_at"][:19], "%Y-%m-%d %H:%M:%S") >= dt.timedelta(minutes=minutes)


def _run(task: str, fn) -> dict:
    t0, start = time.time(), db.now()
    try:
        detail, ok = fn(), True
    except Exception as e:  # noqa: BLE001 — 定时任务出错只记录，不能拖垮服务
        log.exception("scheduled task %s failed", task)
        detail, ok = {"error": f"{type(e).__name__}: {e}"[:300]}, False
    db.x("INSERT INTO scheduler_runs(task,ok,detail,started_at,seconds) VALUES(?,?,?,?,?)",
         (task, int(ok), json.dumps(detail, ensure_ascii=False, default=str)[:4000], start, round(time.time() - t0, 3)))
    return {"task": task, "ok": ok, "detail": detail}


def _backup() -> dict:
    from . import dr
    m = dr.backup_all("system:scheduler")
    out = {"backup": m["name"], "files": len(m["files"])}
    if dr.offsite_state()["ready"]:
        out["offsite"] = dr.offsite_copy(m["name"], "system:scheduler")["ok"]
    return out


def tick() -> list[dict]:
    """执行一轮到期的任务。也供测试和运维手动调用。"""
    from . import alerting, dr, opsconfig, reviewops
    done = []
    sch = opsconfig.get("dr_schedule")
    if sch["enabled"]:
        bs = dr.listing()
        age_min = None if not bs else (dt.datetime.now() - dt.datetime.strptime(bs[0]["created_at"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
        if age_min is None or age_min >= sch["interval_minutes"]:
            done.append(_run("dr_backup", _backup))
    if _due("sla_sweep", EVERY["sla_sweep"]):
        done.append(_run("sla_sweep", lambda: {"escalated": reviewops.sla_sweep()}))
    if _due("alerts", EVERY["alerts"]):
        done.append(_run("alerts", lambda: {k: v for k, v in alerting.dispatch().items() if k != "channels"}))
    if _due("outbox", EVERY.get("outbox", 1)):  # V2.1：回推队列（只投到平台自己配置的回调地址）
        from . import outbox
        done.append(_run("outbox", outbox.deliver_due))
    from . import adapters
    for pid in adapters.due():  # V2.1：只读拉取适配器（poll_minutes>0 的平台；默认不开启）
        done.append(_run(f"adapter:{pid}", lambda pid=pid: adapters.sync(pid)))
    return done


def _loop():
    while True:
        try:
            tick()
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        time.sleep(60)


def case_tick():
    from . import rules

    if _due("case_sweep", 1):
        return _run("case_sweep", rules.sweep)
    return None


def _case_loop():
    while True:
        try:
            case_tick()
        except Exception:  # noqa: BLE001
            log.exception("case sweep tick failed")
        time.sleep(60)


def start() -> bool:
    with _start_lock:
        if config.env("SCHEDULER_ENABLED", "1") == "0" or _started.is_set():
            return False
        _started.set()
        threading.Thread(target=_case_loop, name="case-scheduler", daemon=True).start()
        threading.Thread(target=_loop, name="ops-scheduler", daemon=True).start()
        return True


def runs(limit: int = 50) -> list[dict]:
    return db.q("SELECT * FROM scheduler_runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))

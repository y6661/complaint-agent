"""外部告警适配器（Aris 2026-12-06 决策 7）。

- 告警来源：驾驶舱 cockpit.alerts()（举报激增、误杀率、高危漏判、SLA 超时积压、接口 / 任务失败等）和容灾未达标。
- 分级：info / warning / critical；每个通道有 min_level，低于它的不发。
- 去重：同一告警 key、同一级别在 dedupe_minutes 内只发一次；级别升高立即再发。
- 频率限制：每小时所有通道合计最多 max_per_hour 条，超出的记为 rate_limited。
- 恢复通知：之前发过的告警消失后发一条「已恢复」（recovery_notice）。
- 脱敏：外发文本只带告警名称、级别、数量和方法说明，不带案件编号、用户、原文；再对 6 位以上数字、邮箱、手机号、URL 参数打码。
- 通道：企业微信群机器人 Webhook（已实现，默认关闭）；邮件通过 SMTP 发送并默认关闭，短信仍预留。
  Webhook 地址只从环境变量读（opsconfig 里只存变量名）。没开启或没配地址时只在 alert_outbox 里记 disabled / not_configured，
  不发任何外部请求，不产生费用。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request
from threading import Lock

from . import alert_email, config, db, opsconfig

SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_state (
  key TEXT PRIMARY KEY, name TEXT, level TEXT, active INTEGER, first_seen TEXT, last_seen TEXT, last_sent TEXT DEFAULT '',
  last_sent_level TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS alert_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, alert_key TEXT, kind TEXT, level TEXT, text TEXT, status TEXT,
  detail TEXT DEFAULT '', created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
db.add_columns("alert_state", {"recovery_pending": "INTEGER NOT NULL DEFAULT 0",
                               "first_outbox_id": "INTEGER NOT NULL DEFAULT 0"})

_dispatch_lock = Lock()

RANK = {"info": 0, "warning": 1, "critical": 2}
LEVEL_CN = {"info": "提示", "warning": "警告", "critical": "严重"}
CHANNELS = {"wecom": "企业微信群机器人", "sms": "短信（预留）", "email": "邮件（SMTP）"}
_MASKS = [(re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "***@***"),
          (re.compile(r"(https?://[^\s?]+)\?\S*"), r"\1?***"),
          (re.compile(r"\d{6,}"), lambda m: m.group()[:2] + "*" * (len(m.group()) - 4) + m.group()[-2:])]


def mask(text: str) -> str:
    for pat, rep in _MASKS:
        text = pat.sub(rep, text)
    return text


def _ago(minutes: float) -> str:
    return (dt.datetime.now() - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def collect() -> list[dict]:
    from . import cockpit, dr
    out = [{"key": a["key"], "name": a["name"], "level": a["level"], "message": a.get("message", ""),
            "value": a.get("value"), "method": a.get("method", "")} for a in cockpit.alerts()]
    st = dr.status()
    if st["gaps"]:
        out.append({"key": "dr_not_compliant", "name": "容灾未达标", "level": "warning", "value": len(st["gaps"]),
                    "message": "；".join(st["gaps"]), "method": "RPO / RTO / 定时备份 / 异地加密备份任一项未达标"})
    return out


def render(a: dict, kind: str = "alert") -> str:
    """外发文本：只有名称、级别、数量、说明，不带案件编号和用户信息，再整体脱敏。"""
    if kind == "recovery":
        return mask(f"【已恢复】{a['name']}：告警条件已消失。")
    value = f"（{a['value']}）" if isinstance(a.get("value"), (int, float)) else ""
    return mask(f"【{LEVEL_CN.get(a['level'], a['level'])}】{a['name']}{value}：{a.get('message', '')}。判定方法：{a.get('method', '')}")


def _wecom_send(url: str, text: str) -> tuple[str, str]:
    body = json.dumps({"msgtype": "markdown", "markdown": {"content": text}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            res = json.loads(r.read().decode("utf-8") or "{}")
        return ("sent", "") if res.get("errcode", 0) == 0 else ("failed", f"errcode {res.get('errcode')}")
    except (OSError, ValueError) as e:
        return "failed", type(e).__name__


def channel_status() -> dict:
    chs = opsconfig.get("alert_channels")
    out = {}
    for name, c in chs.items():
        if name == "wecom":
            configured = bool(config.env(c["webhook_env"], ""))
            st = ("已启用" if configured else "已启用但未配置 Webhook（环境变量 " + c["webhook_env"] + " 为空）") if c["enabled"] else "未启用"
            out[name] = {"name": CHANNELS[name], "enabled": c["enabled"], "configured": configured, "min_level": c["min_level"],
                         "webhook_env": c["webhook_env"], "status": st, "will_send": c["enabled"] and configured}
        elif name == "email":
            configured = alert_email.settings() is not None
            out[name] = {"name": CHANNELS[name], "enabled": c["enabled"], "configured": configured,
                         "min_level": c["min_level"], "will_send": c["enabled"] and configured,
                         "status": ("已启用" if configured else "已启用但缺少 SMTP 配置") if c["enabled"] else "未启用"}
        else:
            out[name] = {"name": CHANNELS[name], "enabled": False, "configured": False, "status": "预留，未接入", "will_send": False}
    return out


def _deliver(alert_key: str, kind: str, level: str, text: str, sender, first_seen: str, first_outbox_id: int) -> list[dict]:
    pol = opsconfig.get("alert_policy")
    res = []
    for name, c in channel_status().items():
        if name == "sms" or (name == "email" and not c["enabled"]):
            continue
        last = db.one("""SELECT id, level, created_at FROM alert_outbox WHERE channel=? AND alert_key=?
                         AND kind='alert' AND status='sent' AND id>? AND created_at>=? ORDER BY id DESC LIMIT 1""",
                      (name, alert_key, first_outbox_id, first_seen))
        if kind == "recovery":
            if not last or db.one("""SELECT 1 FROM alert_outbox WHERE channel=? AND alert_key=? AND id>?
                                     AND kind='recovery' AND status IN ('sent','disabled') LIMIT 1""",
                                  (name, alert_key, last["id"])):
                continue
        if kind == "alert" and last and last["created_at"] >= _ago(pol["dedupe_minutes"]) and RANK[level] <= RANK[last["level"]]:
            continue
        if kind == "alert" and RANK.get(level, 0) < RANK[c["min_level"]]:
            continue
        if not c["enabled"]:
            status, detail = "disabled", ""
        elif not c["configured"]:
            status, detail = "not_configured", ""
        elif db.one("SELECT COUNT(*) n FROM alert_outbox WHERE status='sent' AND created_at>=?", (_ago(60),))["n"] >= pol["max_per_hour"]:
            status, detail = "rate_limited", f"每小时最多 {pol['max_per_hour']} 条"
        elif name == "wecom":
            url = config.env(c["webhook_env"], "")
            status, detail = (sender or _wecom_send)(url, text)
        else:
            status, detail = alert_email.send(text)
        db.x("INSERT INTO alert_outbox(channel,alert_key,kind,level,text,status,detail,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (name, alert_key, kind, level, text, status, detail, db.now()))
        res.append({"channel": name, "alert": alert_key, "kind": kind, "status": status})
    return res


def dispatch(alerts: list[dict] | None = None, sender=None) -> dict:
    """处理告警并重试恢复通知，串行化定时与手动发送。"""
    with _dispatch_lock:
        return _dispatch(alerts, sender)


def _dispatch(alerts, sender) -> dict:
    pol = opsconfig.get("alert_policy")
    cur = {a["key"]: a for a in (collect() if alerts is None else alerts)}
    now = db.now()
    sent, skipped = [], []
    for key, a in cur.items():
        db.x("""INSERT INTO alert_state(key,name,level,active,first_seen,last_seen,first_outbox_id)
                VALUES(?,?,?,1,?,?,(SELECT COALESCE(MAX(id),0) FROM alert_outbox))
                ON CONFLICT(key) DO UPDATE SET name=excluded.name, level=excluded.level, active=1, last_seen=excluded.last_seen,
                recovery_pending=0,
                first_seen=CASE WHEN alert_state.active=1 THEN alert_state.first_seen ELSE excluded.first_seen END,
                first_outbox_id=CASE WHEN alert_state.active=1 THEN alert_state.first_outbox_id ELSE excluded.first_outbox_id END""",
             (key, a["name"], a["level"], now, now))

        episode = db.one("SELECT first_seen, first_outbox_id FROM alert_state WHERE key=?", (key,))
        r = _deliver(key, "alert", a["level"], render(a), sender, **episode)
        if not r:
            skipped.append(key)
        if any(item["status"] == "sent" for item in r):
            db.x("UPDATE alert_state SET last_sent=?, last_sent_level=? WHERE key=?", (now, a["level"], key))
        sent += r
    for st in db.q("SELECT * FROM alert_state WHERE active=1"):
        if st["key"] in cur:
            continue
        db.x("UPDATE alert_state SET active=0, last_seen=?, recovery_pending=? WHERE key=?",
             (now, int(pol["recovery_notice"]), st["key"]))
    for st in db.q("SELECT * FROM alert_state WHERE recovery_pending=1"):
        attempts = []
        if pol["recovery_notice"]:
            attempts = _deliver(st["key"], "recovery", st["level"], render(st, "recovery"), sender,
                                st["first_seen"], st["first_outbox_id"])
        if not any(item["status"] in ("failed", "rate_limited", "not_configured") for item in attempts):
            db.x("UPDATE alert_state SET recovery_pending=0 WHERE key=?", (st["key"],))
        sent += attempts
    return {"active": len(cur), "deliveries": sent, "deduped": skipped, "channels": channel_status()}


def outbox(limit: int = 100) -> list[dict]:
    return db.q("SELECT * FROM alert_outbox ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))

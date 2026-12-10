"""证据不足时持续监测被举报人（V2.3.1）。

平台负责人的口径（2026-12-10）：举报的证据已删除、站内查不到，或现阶段不足以判违规时，判不违规，但要持续监测被举报人；
熟人借钱这类案件还要给举报人弹风险提示。

做法：复用风险资产库的「观察名单」（risk_assets，type=account，list=watch，category=monitor），不新建表。
- start()：把被举报人加入监测，默认 30 天（rules 配置 watch.days）；已在监测中的延长到期时间。
  人工驳回时勾选、A 研判结论建议 → 直接生效；B 影子建议 → 只进候选（pending），要人工在风险资产页审核后才生效。
- active()：某账号当前生效的监测记录（带关联案件）。
- 观察期内这个人再被举报：案件排到最前（priority=0），审计里写明关联案件，研判结论是“不违规”时也不自动驳回，转人工。
- warn_reporter()：给举报人发固定模板的风险提示（不让模型写），每个案件只发一次。
监测不是处罚：不改变被监测人的任何状态，只让他之后的案件被看见、被提级。
"""
from __future__ import annotations

import json

from . import assets, db

CATEGORY = "monitor"
DEFAULT_DAYS = 30
WARNING = ("安全提醒：你举报的私信里有借钱、转账等内容。请不要向对方转账；如果对方自称熟人、同事，请先通过电话、当面等"
           "站外可靠方式核实身份。平台会持续关注对方账号，如有新情况可以随时补充举报。")


def _days() -> int:
    from .rules import load_cfg
    try:
        return max(1, min(365, int((load_cfg().get("watch") or {}).get("days", DEFAULT_DAYS))))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def active(account: str, platform: str = "default") -> list[dict]:
    """account 当前生效（已审核、未过期）的监测记录。"""
    if not account:
        return []
    rows = db.q("""SELECT * FROM risk_assets WHERE type='account' AND list='watch' AND norm_value=? AND status='approved'
                   AND (expires_at='' OR expires_at>=?) AND platform_id IN ('', ?) ORDER BY id""",
                (assets.norm_value("account", account), db.now(), platform or "default"))
    return [_view(r) for r in rows]


def _view(r: dict) -> dict:
    try:
        ev = json.loads(r.get("evidence") or "{}")
    except ValueError:
        ev = {}
    return {"asset_id": r["id"], "account": r["value"], "expires_at": r["expires_at"], "status": r["status"],
            "cases": ev.get("cases") or [], "reason": ev.get("reason") or "", "category": r.get("category") or ""}


def start(case: dict, reason: str, actor: str, *, approve: bool = True) -> dict | None:
    """把案件的被举报人加入监测。approve=False（B 影子建议）只进候选，人工审核后才生效。返回监测记录。"""
    from .rules import audit
    who = (case.get("accused") or "").strip()
    if not who:
        return None
    pid = case.get("platform_id") or "default"
    until = assets.days_from_now(_days())
    nv = assets.norm_value("account", who)
    old = db.one("SELECT * FROM risk_assets WHERE type='account' AND norm_value=? AND list='watch' AND platform_id=?", (nv, pid))
    if old:
        ev = _view(old)
        cases = list(dict.fromkeys([*ev["cases"], case["no"]]))[-20:]
        status = old["status"]
        if approve and status in ("pending", "expired", "disabled", "rejected"):
            status = "approved"
        expires = max(old["expires_at"] or "", until) if old["expires_at"] else ""
        db.x("UPDATE risk_assets SET evidence=?, expires_at=?, status=?, reviewed_by=CASE WHEN ?='approved' THEN ? ELSE reviewed_by END,"
             " updated_at=? WHERE id=?",
             (json.dumps({"reason": reason[:200], "cases": cases}, ensure_ascii=False), expires, status, status, actor,
              db.now(), old["id"]))
        assets._history(old["id"], actor, f"监测：案件 {case['no']}，{reason[:100]}（到期 {expires or '不过期'}）")
        rec = _view(db.one("SELECT * FROM risk_assets WHERE id=?", (old["id"],)))
    else:
        a = assets.add({"type": "account", "value": who, "list": "watch", "category": CATEGORY, "confidence": 0.5,
                        "source": "staff_case" if actor.startswith("staff:") else "system", "approve": approve,
                        "evidence": json.dumps({"reason": reason[:200], "cases": [case["no"]]}, ensure_ascii=False),
                        "expires_at": until, "platform_id": pid}, actor, f"监测：案件 {case['no']}，{reason[:100]}")
        rec = _view(a)
    audit(case["id"], actor, "持续监测被举报人" if rec["status"] == "approved" else "建议监测被举报人（待审核）",
          {"account": who, "until": rec["expires_at"], "reason": reason[:200], "asset": rec["asset_id"]})
    return rec


def warn_reporter(case: dict, actor: str) -> bool:
    """给举报人发固定模板的风险提示，每个案件只发一次。"""
    from . import community as cm
    from .rules import _notify_reporter, audit
    if not case.get("reporter"):
        return False
    if db.one("SELECT id FROM audit WHERE case_id=? AND action='风险提示举报人'", (case["id"],)):
        return False
    cm.notify(case["reporter"], WARNING)
    _notify_reporter(case, WARNING)
    audit(case["id"], actor, "风险提示举报人", {"text": WARNING})
    return True


def on_new_case(case: dict) -> list[dict]:
    """新案件受理后调用：被举报人在监测期就提级，并在审计里写明关联案件。返回生效的监测记录。"""
    from .rules import audit, update_case
    recs = active(case.get("accused") or "", case.get("platform_id") or "default")
    if recs:
        update_case(case["id"], priority=0)
        audit(case["id"], "rules", "被举报人在监测期",
              {"cases": sorted({n for r in recs for n in r["cases"] if n != case["no"]}),
               "until": max(r["expires_at"] or "" for r in recs), "reason": recs[-1]["reason"]})
    return recs


def apply_follow_up(case: dict, follow_up, actor: str, *, approve: bool = True, decided: bool = True) -> None:
    """按研判结论里的后续建议执行：watch_accused → 加入监测；warn_reporter → 案件已结案（decided）时给举报人发提示。"""
    items = [x for x in (follow_up or []) if x in ("watch_accused", "warn_reporter")]
    if "watch_accused" in items:
        start(case, "研判建议：证据不足或现阶段不违规，持续监测", actor, approve=approve)
    if "warn_reporter" in items and decided and approve:
        warn_reporter(case, actor)

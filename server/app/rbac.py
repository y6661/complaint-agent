"""后台角色与权限（V0.9）。7 种角色，按权限点授权，所有写操作写审计。

角色：
- admin          系统管理员：全部权限
- reviewer       审核员：审核案件（轻中度处罚、驳回）、标注、仲裁、审核风险资产
- labeler        标注员：只做初标
- rule_manager   规则运营：规则/词库/风险资产/知识库编辑，规则沙箱，策略实验
- model_manager  模型运营：模型注册表、向量知识库、实验
- ops            运维：定时任务、执行恢复、急停开关、备份
- auditor        审计员：只读，含审计日志（不能改任何东西）

STAFF_TOKENS 写法不变：名字:角色:口令（口令至少 12 位）。旧的 admin / reviewer 角色含义不变。
"""
from __future__ import annotations

ROLES = ("admin", "reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor")
ROLE_CN = {"admin": "管理员", "reviewer": "审核员", "labeler": "标注员", "rule_manager": "规则运营", "model_manager": "模型运营",
           "ops": "运维", "auditor": "审计员"}

PERMS = {
    "view": set(ROLES),
    "audit.view": {"admin", "auditor", "ops"},
    "case.read": {"admin", "reviewer"},
    "support.read": {"admin", "reviewer"},
    "label.read": {"admin", "labeler", "reviewer", "model_manager"},
    "label.evidence": {"admin", "labeler", "reviewer"},
    "label.quality": {"admin", "reviewer", "model_manager"},
    "assets.read": {"admin", "reviewer", "rule_manager"},
    "kb.read": {"admin", "rule_manager", "model_manager"},
    "policy.read": {"admin", "reviewer", "rule_manager", "model_manager"},
    "case.review": {"admin", "reviewer"},
    "case.heavy": {"admin"},
    "case.revoke": {"admin"},
    "rules.edit": {"admin", "rule_manager"},
    "rules.read": {"admin", "rule_manager"},
    "rules.registry": {"admin", "reviewer", "rule_manager", "auditor"},
    "features.read": {"admin", "rule_manager", "model_manager", "auditor"},
    "rules.sandbox": {"admin", "rule_manager", "reviewer"},
    "assets.edit": {"admin", "rule_manager"},
    "assets.review": {"admin", "rule_manager", "reviewer"},
    "kb.edit": {"admin", "rule_manager", "model_manager"},
    "model.manage": {"admin", "model_manager"},
    "model.read": {"admin", "model_manager", "auditor"},
    "label.first": {"admin", "reviewer", "labeler"},
    "label.arbitrate": {"admin", "reviewer"},
    "label.export": {"admin", "model_manager"},
    "experiment.run": {"admin", "rule_manager", "model_manager"},
    "experiment.read": {"admin", "rule_manager", "model_manager"},
    "llm.costs.read": {"admin", "model_manager", "ops", "auditor"},
    "ops.run": {"admin", "ops"},
    "ops.pause": {"admin", "ops"},
    "system.config": {"admin"},
    # V2 Batch 2：导入样本、数据集、离线评测
    "data.ingest": {"admin", "model_manager"},
    "data.read": {"admin", "model_manager", "ops", "auditor"},
    "data.records": {"admin", "model_manager"},
    "dataset.read": {"admin", "model_manager", "auditor"},
    "dataset.manage": {"admin", "model_manager"},
    "eval.read": {"admin", "model_manager", "auditor"},
    "eval.run": {"admin", "model_manager"},
}


def can(role: str, perm: str) -> bool:
    return role in PERMS.get(perm, set())


def matrix() -> list[dict]:
    return [{"perm": p, "roles": sorted(r)} for p, r in PERMS.items()]

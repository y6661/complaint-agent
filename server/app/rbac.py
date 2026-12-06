"""后台角色与权限（V0.9）。7 种角色，按权限点授权，所有写操作写审计。

角色：
- admin          系统管理员：全部权限
- reviewer       审核员：审核案件（轻中度处罚、驳回）、标注、仲裁、审核风险资产
- labeler        标注员：只做初标
- rule_manager   规则运营：规则/词库/风险资产/知识库编辑，规则沙箱，策略实验
- model_manager  模型运营：模型注册表、向量知识库、实验
- ops            运维：定时任务、执行恢复、急停开关、备份
- auditor        审计员 / 观察者：只读，含审计日志（不能改任何东西）
- governance_lead 治理负责人（V2 No.016）：审批发布、生产发布与回滚、风险事件、只读全局指标
- qa             质检（V2 No.013）：质检抽检与纠错候选

V2 产品设计的八种角色与这里的对应：超级管理员=admin，治理负责人=governance_lead，策略运营=rule_manager，
算法工程师=model_manager，审核员=reviewer（labeler 是只做初标的审核员子角色），质检人员=qa，运维人员=ops，观察者=auditor。
职责分离：创建者不能审批自己的发布（lifecycle 强制），临时授权见 staff_access.grant。

STAFF_TOKENS 写法不变：名字:角色:口令（口令至少 12 位）。旧的 admin / reviewer 角色含义不变。
"""
from __future__ import annotations

ROLES = ("admin", "reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor", "governance_lead", "qa")
ROLE_CN = {"admin": "超级管理员", "reviewer": "审核员", "labeler": "标注员", "rule_manager": "策略运营", "model_manager": "算法工程师",
           "ops": "运维", "auditor": "观察者 / 审计员", "governance_lead": "治理负责人", "qa": "质检人员"}

PERMS = {
    "view": set(ROLES),
    "audit.view": {"admin", "auditor", "ops"},
    "case.read": {"admin", "reviewer"},
    "support.read": {"admin", "reviewer"},
    "label.read": {"admin", "labeler", "reviewer", "model_manager"},
    "label.evidence": {"admin", "labeler", "reviewer"},
    "label.quality": {"admin", "reviewer", "model_manager"},
    "assets.read": {"admin", "reviewer", "rule_manager", "governance_lead"},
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
    "assets.review": {"admin", "rule_manager", "reviewer", "governance_lead"},
    "assets.activate": {"admin", "governance_lead"},   # V2 No.006 分级生效：黑名单资产生效
    "kb.edit": {"admin", "rule_manager", "model_manager"},
    "model.manage": {"admin", "model_manager"},
    "model.read": {"admin", "model_manager", "auditor"},
    "model.train": {"admin", "model_manager"},
    "workflow.read": {"admin", "governance_lead", "rule_manager", "model_manager", "auditor"},   # V2 No.010
    "workflow.test": {"admin", "rule_manager", "model_manager"},                                  # 校验与试跑（不执行写操作）
    "workflow.live": {"admin", "governance_lead"},                                                # 正式运行生产版本
    "fusion.read": {"admin", "governance_lead", "rule_manager", "model_manager", "auditor"},      # V2 No.011
    "penalty.read": {"admin", "governance_lead", "rule_manager", "reviewer", "auditor"},          # V2 No.012
    "execution.read": {"admin", "governance_lead", "ops", "auditor"},          # V2 No.007：提交训练任务（训练 ≠ 上线，上线走生命周期审批）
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
    # V2 Batch 3：统一版本生命周期、风险事件、接口注册
    "release.read": {"admin", "governance_lead", "rule_manager", "model_manager", "auditor", "ops"},
    "release.submit": {"admin", "rule_manager", "model_manager", "governance_lead"},
    "release.approve": {"admin", "governance_lead"},
    "release.production": {"admin", "governance_lead"},
    "release.pause": {"admin", "governance_lead", "ops"},
    "event.read": {"admin", "governance_lead", "reviewer", "rule_manager", "auditor"},
    "event.manage": {"admin", "governance_lead", "reviewer", "rule_manager"},
    "event.patrol": {"admin", "governance_lead", "ops"},
    "capability.read": {"admin", "governance_lead", "rule_manager", "model_manager", "auditor"},
    "capability.manage": {"admin", "rule_manager", "model_manager"},
    "grant.manage": {"admin"},
    "changes.read": {"admin", "governance_lead", "auditor"},
    # V2 Batch 7：审核调度、质检、纠错闭环（No.013）、策略实验（No.014）、驾驶舱（No.015）、数据范围与容灾（No.016）
    "review.queue": {"admin", "governance_lead", "reviewer", "qa"},
    "review.assign": {"admin", "governance_lead"},
    "review.policy": {"admin", "governance_lead"},
    "qa.read": {"admin", "governance_lead", "qa", "auditor"},
    "qa.sample": {"admin", "governance_lead", "qa"},
    "qa.judge": {"admin", "qa"},
    "correction.read": {"admin", "governance_lead", "qa", "rule_manager", "model_manager", "auditor"},
    "correction.manage": {"admin", "governance_lead", "rule_manager", "model_manager"},
    "experiment.approve": {"admin", "governance_lead"},
    "cockpit.read": {"admin", "governance_lead", "rule_manager", "model_manager", "ops", "auditor", "qa"},
    "scope.manage": {"admin"},
    "dr.read": {"admin", "ops", "auditor", "governance_lead"},
    "dr.run": {"admin", "ops"},
    # Aris 2026-12-06：运维参数（SLA / 容灾目标 / 定时与异地备份 / 告警通道）与外部告警
    "ops.settings.read": {"admin", "ops", "governance_lead", "auditor"},
    "ops.settings": {"admin"},
    "alert.manage": {"admin", "ops", "governance_lead"},
    # V2.1：业务平台（租户）。建平台 / 轮换密钥 / 停用只给 admin
    "platform.read": {"admin", "ops", "governance_lead", "auditor"},
    "platform.manage": {"admin"},
}


def can(role: str, perm: str) -> bool:
    return role in PERMS.get(perm, set())


def matrix() -> list[dict]:
    return [{"perm": p, "roles": sorted(r)} for p, r in PERMS.items()]

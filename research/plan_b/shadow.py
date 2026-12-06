"""Offline-only shadow handoff contract. No production or transport adapter."""
from dataclasses import dataclass

from .adaptive import Limits, investigate_event
from .contracts import Scope, code, digest

RESEARCH_PERMISSION = "plan_b.synthetic.read"


@dataclass(frozen=True)
class ShadowGrant:
    principal: str
    event_scope: Scope
    permissions: frozenset

    def __post_init__(self):
        code(self.principal)
        if not isinstance(self.event_scope, Scope):
            raise ValueError("an explicit event scope is required")
        object.__setattr__(self, "permissions", frozenset(self.permissions))


class OfflineShadowAdapter:
    def __init__(self, *, enabled=False):
        self.enabled = enabled is True

    def prepare(self, fixture, grant, *, limits=Limits(), hints=()):
        if not self.enabled or RESEARCH_PERMISSION not in grant.permissions:
            raise PermissionError("offline shadow investigation disabled or unauthorized")
        if grant.event_scope.source_id != "synthetic":
            raise PermissionError("only the synthetic adapter is available")
        report = investigate_event(fixture, grant.event_scope, limits=limits, hints=hints)
        supported = [item for item in report["hypotheses"] if item["status"] == "supported"]
        draft = {
            "platform_id": grant.event_scope.platform_id, "event_id": grant.event_scope.event_id,
            "status": report["status"], "root_cause_status": "UNKNOWN",
            "alert_verification": report["alert_verification"],
            "evidence_class": "offline_statistical_observation_unmapped",
            "evidence_refs": sorted({item["holdout_ref"] for item in supported}),
            "hypothesis_count": len(supported), "stop_reason": report["stop_reason"],
            "external_write": False, "auto_punish": False, "human_review_required": True,
            "delivery": "local_draft",
        }
        # The consumer may correlate drafts without needing raw payload or record data.
        draft["draft_id"] = digest(draft)
        return draft

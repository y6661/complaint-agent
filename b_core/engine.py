"""B 的推理引擎（假设、检验、证据账本、结论核对）。目前代码仍在 research/plan_b，这里统一引用；
第 ③ 步整体搬进 b_core 时只改这个文件。

按需加载：用到时才 import 引擎，所以引擎缺失时 import b_core 不会失败，服务端照常走 A（和拆分前一样）。"""
import importlib
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]

_NAMES = {
    "Limits": "adaptive",
    "CognitivePolicy": "cognition", "investigate_cognitively": "cognition",
    "MAX_EXCERPT": "cognitive_tools", "Tool": "cognitive_tools", "ToolGrant": "cognitive_tools",
    "COHORTS": "contracts", "Scope": "contracts",
}
__all__ = list(_NAMES)


def __getattr__(name):
    if name not in _NAMES:
        raise AttributeError(name)
    if (_ROOT / "research" / "plan_b").is_dir() and str(_ROOT) not in sys.path:
        sys.path.append(str(_ROOT))
    value = getattr(importlib.import_module("research.plan_b." + _NAMES[name]), name)
    globals()[name] = value
    return value

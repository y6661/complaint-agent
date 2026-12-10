"""命令行：让 B 判一个 JSON 案件文件（格式见 b_core/json_case.py）。

    python -m b_core 案件.json --dry-run          # 不调模型、不花钱：看 B 能用哪些工具、开查前预读到了什么
    python -m b_core 案件.json --env server/.env  # 真跑：调模型，打印结论；--out 报告.json 保存完整报告

密钥只从环境变量（或 --env 指定的 .env 文件）读，不会打印。
"""
from __future__ import annotations

import argparse
import json
import sys

from . import investigate, system_prompt
from .json_case import JsonCase


def _dry(ctx_box):
    def plan(ctx):
        ctx_box.append(ctx)
        return {"actions": [{"action": "stop"}]}
    return plan


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m b_core", description="B 调查内核：判一个 JSON 案件文件")
    ap.add_argument("case", help="案件 JSON 文件")
    ap.add_argument("--dry-run", action="store_true", help="不调模型：只列工具和预读的证据")
    ap.add_argument("--env", help="读取 KEY=VALUE 格式的 .env 文件（LLM_API_KEY / LLM_BASE_URL / LLM_MODEL）")
    ap.add_argument("--out", help="把完整报告写到这个 JSON 文件")
    ap.add_argument("--price-in", type=float, default=2.0, help="输入每百万 token 价格（元），用于估算花费")
    ap.add_argument("--price-out", type=float, default=8.0, help="输出每百万 token 价格（元）")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    jc = JsonCase.load(a.case)
    system = system_prompt(jc.community, jc.rules.policy())
    if a.dry_run:
        box = []
        report = investigate(jc.case, evidence=jc.evidence, rules=jc.rules, planner=_dry(box),
                             precedents=jc.precedents, platform_cases=jc.platform_cases)
        ctx = box[0] if box else {}
        print(f"案件 {jc.case.case_no}：系统提示词 {len(system)} 字，对象 {len(report.get('objects') or {})} 个")
        print("可用工具：" + "、".join(t["name"] for t in ctx.get("tools") or []))
        for e in (ctx.get("evidence") or {}).values():
            print(f"预读 {e['tool']}：{json.dumps(e['signals'], ensure_ascii=False)}")
        return 0

    from .model import ChatPlanner, load_env
    if a.env:
        load_env(a.env)
    planner = ChatPlanner(system)
    report = investigate(jc.case, evidence=jc.evidence, rules=jc.rules, planner=planner,
                         precedents=jc.precedents, platform_cases=jc.platform_cases)
    con = report.get("conclusion") or {}
    u = planner.usage
    cost = (u["prompt_tokens"] * a.price_in + u["completion_tokens"] * a.price_out) / 1e6
    print(json.dumps({"case": jc.case.case_no, "decision": con.get("decision") or "unknown", "rule": con.get("rule") or "",
                      "reason": con.get("reason") or "", "quotes": [q.get("quote") for q in con.get("quotes") or []],
                      "follow_up": con.get("follow_up") or [], "stop_reason": report.get("stop_reason"),
                      "model_calls": u["calls"], "tokens": u["prompt_tokens"] + u["completion_tokens"],
                      "est_cost_yuan": round(cost, 4), "model_seconds": u["seconds"]}, ensure_ascii=False, indent=2))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())

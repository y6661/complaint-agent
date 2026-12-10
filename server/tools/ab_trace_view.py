"""A/B 评测逐步回看：在本机起一个只读小网页，按案件看标准答案、A 和 B 每一轮模型的输入输出。

用法（在 server/ 目录下）：
  python -m tools.ab_trace_view eval-out/full1            打开 http://127.0.0.1:8792
  python -m tools.ab_trace_view eval-out/full1 --port 8800

数据来自评测目录里的 results.jsonl 和 db/complaint.db（llm_traces、agent_b_shadow、cases 表），只读，不改任何东西。
逐步记录要在评测时开着 LLM_TRACE（ab_eval 默认开）；没开时只显示结论和工具调用。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def load(out: Path):
    rows = {}
    for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            rows[r["case_id"]] = r  # 续跑时同一案件取最后一次
    db = sqlite3.connect(f"file:{out / 'db' / 'complaint.db'}?mode=ro", uri=True, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return rows, db


def ok(pred, truth):
    if not pred:
        return None
    pred = "uncertain" if pred == "unknown" else pred
    return pred == truth.get("decision") or pred in (truth.get("acceptable") or [])


def listing(rows):
    out = []
    for r in rows.values():
        t = r.get("truth") or {}
        a, b = (r.get("a") or {}).get("decision"), (r.get("b") or {}).get("decision")
        out.append({"case_id": r["case_id"], "category": r.get("category"), "difficulty": r.get("difficulty"),
                    "traps": r.get("traps") or [], "truth": t.get("decision"), "a": a, "b": b,
                    "a_ok": ok(a, t), "b_ok": ok(b, t), "error": bool(r.get("error"))})
    return sorted(out, key=lambda x: x["case_id"])


def detail(rows, db, case_id):
    r = rows.get(case_id)
    if not r:
        return None
    case = db.execute("SELECT * FROM cases WHERE id=?", (r.get("cid"),)).fetchone()
    no = case["no"] if case else ""
    has_traces = db.execute("SELECT 1 FROM sqlite_master WHERE name='llm_traces'").fetchone()
    steps = [dict(x) for x in db.execute("SELECT purpose,step,kind,input,output,created_at FROM llm_traces WHERE ref=? ORDER BY id",
                                         (no,))] if has_traces and no else []
    for s in steps:
        for k in ("input", "output"):
            try:
                s[k] = json.loads(s[k])
            except (TypeError, ValueError):
                pass
            if isinstance(s[k], str):
                try:
                    s[k] = json.loads(s[k])
                except ValueError:
                    pass
    shadow = db.execute("SELECT report, stop_reason, rounds, tool_calls FROM agent_b_shadow WHERE case_id=? ORDER BY id DESC LIMIT 1",
                        (r.get("cid"),)).fetchone()
    verdict = json.loads(case["verdict"]) if case and case["verdict"] else {}
    return {"row": r, "case": {"no": no, "status": case["status"] if case else "", "reason": case["reason"] if case else "",
                               "target": case["target_id"] if case else "", "route_reason": case["route_reason"] if case else ""},
            "a_verdict": verdict, "a_steps": [s for s in steps if s["purpose"] == "investigate"],
            "b_steps": [s for s in steps if s["purpose"] == "investigate_b"],
            "b_report": json.loads(shadow["report"]) if shadow and shadow["report"] else {},
            "b_meta": dict(shadow) if shadow else {}}


PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><title>A/B 评测逐步回看</title>
<style>
:root{--bg:#f7f8f7;--card:#fff;--line:#e3e6e4;--ink:#1d2421;--mute:#66716c;--ok:#0f766e;--bad:#b42318;--unk:#8a6d00}
@media (prefers-color-scheme:dark){:root{--bg:#111412;--card:#1a1e1c;--line:#2a302d;--ink:#e6ebe8;--mute:#93a09a;--ok:#2dd4bf;--bad:#f97066;--unk:#facc15}}
*{box-sizing:border-box}body{margin:0;font:14px/1.55 system-ui,"PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--ink);display:grid;grid-template-columns:360px 1fr;height:100vh}
aside{border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0}
.filters{padding:12px;display:grid;gap:8px;border-bottom:1px solid var(--line)}
select,input{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink)}
#list{overflow:auto;flex:1}.item{padding:8px 12px;border-bottom:1px solid var(--line);cursor:pointer}.item:hover,.item.on{background:var(--card)}
.item small{color:var(--mute)}main{overflow:auto;padding:20px 28px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:0 0 14px}
h2{margin:0 0 6px;font-size:18px}h3{margin:0 0 8px;font-size:15px}.mute{color:var(--mute)}
.tag{display:inline-block;padding:1px 8px;border-radius:999px;border:1px solid var(--line);margin:0 4px 4px 0;font-size:12px}
.ok{color:var(--ok)}.bad{color:var(--bad)}.unk{color:var(--unk)}
pre{white-space:pre-wrap;word-break:break-word;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;margin:6px 0;max-height:420px;overflow:auto;font:12.5px/1.5 ui-monospace,Consolas,monospace}
details{margin:6px 0}summary{cursor:pointer;color:var(--mute)}.cols{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.step{border-left:3px solid var(--line);padding-left:10px;margin:10px 0}
</style></head><body>
<aside><div class="filters">
<input id="q" placeholder="案件编号，如 S0123">
<select id="cat"><option value="">全部类别</option></select>
<select id="f"><option value="">全部</option><option value="b_wrong">B 答错</option><option value="a_wrong">A 答错</option>
<option value="a_ok_b_wrong">A 对 B 错</option><option value="b_ok_a_wrong">B 对 A 错</option><option value="b_unc">B 拿不准</option><option value="error">运行出错</option></select>
<div class="mute" id="count"></div></div><div id="list"></div></aside>
<main id="main"><p class="mute">左边选一个案件。</p></main>
<script>
const $=s=>document.querySelector(s);let all=[];
const esc=s=>String(s??"").replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
const mark=v=>v===true?'<b class="ok">对</b>':v===false?'<b class="bad">错</b>':'<span class="mute">—</span>';
const pj=v=>esc(typeof v==="string"?v:JSON.stringify(v,null,2));
async function init(){all=await (await fetch("api/cases")).json();
 [...new Set(all.map(x=>x.category))].sort().forEach(c=>$("#cat").insertAdjacentHTML("beforeend",`<option>${esc(c)}</option>`));
 ["#q","#cat","#f"].forEach(s=>$(s).addEventListener("input",draw));draw();}
function draw(){const q=$("#q").value.trim().toUpperCase(),c=$("#cat").value,f=$("#f").value;
 const xs=all.filter(x=>(!q||x.case_id.includes(q))&&(!c||x.category===c)&&(!f||
  (f==="b_wrong"&&x.b_ok===false)||(f==="a_wrong"&&x.a_ok===false)||(f==="a_ok_b_wrong"&&x.a_ok&&x.b_ok===false)||
  (f==="b_ok_a_wrong"&&x.b_ok&&x.a_ok===false)||(f==="b_unc"&&(x.b==="uncertain"||x.b==="unknown"))||(f==="error"&&x.error)));
 $("#count").textContent=`${xs.length} 条`;
 $("#list").innerHTML=xs.map(x=>`<div class="item" data-id="${x.case_id}"><b>${x.case_id}</b> <small>${esc(x.category)} · ${esc(x.difficulty)}</small><br>
 <small>标准 ${esc(x.truth)}　A ${esc(x.a||"-")} ${mark(x.a_ok)}　B ${esc(x.b||"-")} ${mark(x.b_ok)}</small></div>`).join("");
 document.querySelectorAll(".item").forEach(e=>e.onclick=()=>show(e.dataset.id));}
async function show(id){document.querySelectorAll(".item").forEach(e=>e.classList.toggle("on",e.dataset.id===id));
 const d=await (await fetch("api/case?id="+encodeURIComponent(id))).json(),r=d.row,t=r.truth||{};
 const bc=(d.b_report||{}).conclusion||{};
 let h=`<div class="card"><h2>${esc(r.case_id)} <span class="mute">${esc(r.category)} · ${esc(r.difficulty)} · ${esc(r.rule_coverage)}</span></h2>
 ${(r.traps||[]).map(x=>`<span class="tag">${esc(x)}</span>`).join("")}
 <p><b>举报理由：</b>${esc(d.case.reason)}　<span class="mute">被举报对象 ${esc(d.case.target)} · 流程去向 ${esc(r.outcome)}</span></p>
 <p><b>标准答案：</b>${esc(t.decision)} ${esc(t.rule_id||"")}　${esc(t.explanation||"")}</p>
 <details><summary>关键证据 / 反证</summary><pre>${pj({key_evidence:t.key_evidence,counter_evidence:t.counter_evidence,acceptable:t.acceptable})}</pre></details>
 ${r.error?`<p class="bad">运行出错：${esc(r.error)}</p>`:""}</div>
 <div class="cols"><div class="card"><h3>A 研判：${esc(r.a?.decision||"-")} ${esc(r.a?.rule||"")} ${mark(r.a?ok(r.a.decision,t):null)}</h3>
 <p>${esc(d.a_verdict.summary||"")}</p><p class="mute">${esc(d.a_verdict.reasoning||"")}</p>
 <details><summary>A 的完整意见</summary><pre>${pj(d.a_verdict)}</pre></details></div>
 <div class="card"><h3>B 调查：${esc(r.b?.decision||"-")} ${esc(r.b?.rule||"")} ${mark(r.b?ok(r.b.decision,t):null)}</h3>
 <p>${esc(bc.reason||"")}</p><p class="mute">停止原因 ${esc(d.b_meta.stop_reason||"-")} · ${esc(d.b_meta.rounds??"-")} 轮 · ${esc(d.b_meta.tool_calls??"-")} 次工具</p>
 <details><summary>假设与检验</summary><pre>${pj((d.b_report||{}).hypotheses)}</pre></details>
 <details><summary>被拒的动作（${((d.b_report||{}).rejections||[]).length}）</summary><pre>${pj((d.b_report||{}).rejections)}</pre></details></div></div>`;
 h+=steps("A 每一步模型输出",d.a_steps,"A 的输入是对话里最后一条消息（通常是上一步工具的返回）。");
 h+=steps("B 每一轮模型输出",d.b_steps,"B 的输入是整份调查上下文（很长，默认折叠）。");
 $("#main").innerHTML=h;$("#main").scrollTop=0;}
function ok(p,t){if(!p)return null;p=p==="unknown"?"uncertain":p;return p===t.decision||(t.acceptable||[]).includes(p);}
function steps(title,xs,note){if(!xs.length)return `<div class="card"><h3>${title}</h3><p class="mute">没有逐步记录（这条是在开启记录之前跑的）。</p></div>`;
 return `<div class="card"><h3>${title}（${xs.length} 步）</h3><p class="mute">${note}</p>`+xs.map(s=>`<div class="step">
 <b>第 ${s.step} 步</b> <span class="mute">${esc(s.created_at)}</span>
 <details><summary>输入</summary><pre>${pj(s.input&&s.input.content!==undefined?s.input.content:s.input)}</pre></details>
 <pre>${pj(s.output)}</pre></div>`).join("")+`</div>`;}
init();
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser(description="A/B 评测逐步回看（只读）")
    ap.add_argument("out", help="评测输出目录，如 eval-out/full1")
    ap.add_argument("--port", type=int, default=8792)
    args = ap.parse_args()
    rows, db = load(Path(args.out))

    class H(BaseHTTPRequestHandler):
        def _send(self, body, ctype="application/json; charset=utf-8", code=200):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                return self._send(PAGE, "text/html; charset=utf-8")
            if u.path == "/api/cases":
                return self._send(json.dumps(listing(rows), ensure_ascii=False))
            if u.path == "/api/case":
                d = detail(rows, db, (parse_qs(u.query).get("id") or [""])[0])
                return self._send(json.dumps(d, ensure_ascii=False, default=str), code=200 if d else 404)
            self._send("{}", code=404)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
    print(f"共 {len(rows)} 条案件。打开 http://127.0.0.1:{args.port} ，Ctrl+C 结束。")
    srv.serve_forever()


if __name__ == "__main__":
    main()

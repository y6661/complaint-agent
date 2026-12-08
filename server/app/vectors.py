"""向量检索 + BM25 混合检索（V0.5）。

五个知识库（kb）：
- violation  已确认违规案例（人工定案）
- normal     已确认正常案例（人工驳回、申诉成立）——负例召回，防止「像违规」就判违规
- hard       疑难/边界案例（人工与系统不一致、申诉改判、仲裁过）
- appeal     申诉与纠错记录
- policy     规则与政策条文（knowledge/*.md）

设计：
- 向量化器可插拔：默认 HashEmbedder（字符 1~3 元组哈希到 512 维，零依赖、可复现）；
  装了 sentence-transformers 且设置 EMBEDDER=st:<模型目录> 时用语义向量（本项目不自动下载任何模型）。
- 混合检索：BM25 排名 + 向量余弦排名，RRF 融合（k=60），再按元数据过滤（场景、标签、有效期、状态）。
- 入库文本一律 PII 脱敏（手机号/证件号/微信/QQ/邮箱），原文只留在案件快照里。
- 每条记录带出处（来源案件、数据来源、入库人、版本）和有效期；过期/下架的不参与检索。
- 检索结果只作为研判参考和融合信号，不能单独作为处罚依据。
"""
from __future__ import annotations

import array
import hashlib
import heapq
import json
import math
import operator
import os
import re
import threading
from collections import Counter, defaultdict, OrderedDict
from pathlib import Path

from . import config, db
from . import textnorm as tn
from .kb import tokens

KBS = ("violation", "normal", "hard", "appeal", "policy")

SCHEMA = """
CREATE TABLE IF NOT EXISTS vec_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kb TEXT, ref TEXT DEFAULT '', text TEXT, label TEXT DEFAULT '', scene TEXT DEFAULT '', rule_id TEXT DEFAULT '',
  data_source TEXT DEFAULT '', source_case INTEGER, added_by TEXT DEFAULT '', status TEXT DEFAULT 'active',
  created_at TEXT, expires_at TEXT DEFAULT '', embedder TEXT, vector BLOB, meta TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_vec_kb ON vec_items(kb, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_vec_ref ON vec_items(kb, ref);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()
    # V1.1：旧版本默认写的 data_source=real 含义不清，按出处改成明确来源（政策文档 / 人工定案）；其余保持原值，不进线上信号
    db._db.execute("UPDATE vec_items SET data_source='policy_doc' WHERE data_source='real' AND kb='policy'")
    db._db.execute("UPDATE vec_items SET data_source='staff_decided' WHERE data_source='real' AND source_case IS NOT NULL AND added_by LIKE 'staff:%'")
    db._db.commit()
# V2.1：platform_id = '' 是公共政策知识（政策文档，各平台共用）；其他值是该平台私有的案例知识，检索时只看本平台 + 公共。
_had_platform = "platform_id" in {r["name"] for r in db.q("PRAGMA table_info(vec_items)")}
db.add_columns("vec_items", {"platform_id": "TEXT DEFAULT 'default'"})
db.x("CREATE INDEX IF NOT EXISTS idx_vec_scope ON vec_items(kb, platform_id, status)")
if not _had_platform:
    db.x("UPDATE vec_items SET platform_id='' WHERE kb='policy' AND data_source='policy_doc'")
PUBLIC = ""

# ---------------- PII 脱敏 ----------------
_MASKS = [
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[证件号]"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[手机号]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[邮箱]"),
    (re.compile(r"((?:微信|加微信|vx|VX|wx|WX|[Vv]信|加[Vv])\s*(?:号)?\s*[:：]?\s*)[A-Za-z][\w-]{5,19}"), r"\1[微信号]"),
    (re.compile(r"((?:QQ|qq|扣扣)\s*(?:群|号)?\s*[:：]?\s*)\d{5,11}"), r"\1[QQ号]"),
]


def mask_pii(text: str) -> str:
    t = text or ""
    for pat, rep in _MASKS:
        t = pat.sub(rep, t)
    return t


# ---------------- 向量化器 ----------------
class HashEmbedder:
    name = "hash-ngram-512-v1"

    def __init__(self, dim: int = 512):
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        s = tn.squash(text)
        v = [0.0] * self.dim
        if not s:
            return v
        grams = Counter()
        for n in (1, 2, 3):
            for i in range(len(s) - n + 1):
                grams[s[i:i + n]] += 1
        for g, c in grams.items():
            h = int(hashlib.md5(g.encode()).hexdigest()[:8], 16)
            w = (1 + math.log(c)) * (0.5 if len(g) == 1 else 1.0)
            v[h % self.dim] += w if (h >> 31) & 1 else -w
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]


class STEmbedder:  # pragma: no cover - 需要可选依赖和本地模型
    """句向量（V1.1）：sentence-transformers 本地模型，例如 EMBEDDER=st:models/bge-small-zh-v1.5。
    相对路径按 server/data 解析；只读本地目录，不联网下载。入库前先脱敏，与哈希向量一致。"""

    def __init__(self, path: str):
        from sentence_transformers import SentenceTransformer
        p = Path(path)
        if not p.is_absolute():
            p = config.SERVER_DIR / "data" / p
        self.model = SentenceTransformer(str(p), device="cpu", local_files_only=True)
        self.name = "st:" + p.name
        self.dim = self.model.get_sentence_embedding_dimension()

    def embed(self, text: str) -> list[float]:
        return [float(x) for x in self.model.encode([text], normalize_embeddings=True)[0]]

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[float(x) for x in v] for v in self.model.encode(texts, normalize_embeddings=True, batch_size=64)]


_emb = None


def embedder():
    global _emb
    if _emb is None:
        spec = os.getenv("EMBEDDER", "hash")
        if spec.startswith("st:"):
            try:
                _emb = STEmbedder(spec[3:])
            except Exception as e:  # 没装依赖或没有模型：退回哈希向量，不中断服务
                print(f"[vectors] 句向量模型加载失败，退回哈希向量：{e}")
                _emb = HashEmbedder()
        else:
            _emb = HashEmbedder()
    return _emb


def _pack(v: list[float]) -> bytes:
    return array.array("f", v).tobytes()


def _unpack(b: bytes) -> list[float]:
    a = array.array("f")
    a.frombytes(b)
    return a.tolist()


def cos(a: list[float], b: list[float]) -> float:
    return sum(map(operator.mul, a, b))


# ---------------- 写入 ----------------
# V1.1：数据来源必须显式给出，不再默认 real。只有 TRUSTED_SOURCES 进入线上路由信号；合成/模型推断只用于评测和展示
DATA_SOURCES = ("staff_decided", "human_labeled", "policy_doc", "imported", "synthetic", "model_inferred")
TRUSTED_SOURCES = ("staff_decided", "human_labeled", "policy_doc")


def add(kb: str, text: str, ref: str = "", label: str = "", scene: str = "", rule_id: str = "", data_source: str = "",
         source_case: int | None = None, added_by: str = "system", expires_at: str = "", meta: dict | None = None,
         status: str = "active", platform: str = "default") -> int:
    if kb not in KBS:
        raise ValueError(f"kb 只能是 {'/'.join(KBS)}")
    if data_source not in DATA_SOURCES:
        raise ValueError(f"data_source 必须显式指定，且只能是 {'/'.join(DATA_SOURCES)}")
    if data_source == "model_inferred" and kb in ("violation", "normal"):
        raise ValueError("模型推断的结论不能进违规/正常案例库")
    if status not in ("active", "pending"):
        raise ValueError("新增条目状态只能是 active 或 pending")
    if platform == PUBLIC and data_source != "policy_doc":
        raise ValueError("公共知识只能来自政策文档；案例知识必须属于某个平台")
    if source_case is not None:  # 案例知识的平台以案件为准，不信任调用方
        platform = (db.one("SELECT platform_id FROM cases WHERE id=?", (source_case,)) or {}).get("platform_id") or platform
    t = mask_pii(text)[:4000]
    if not tn.squash(t):
        raise ValueError("文本为空")
    e = embedder()
    ref = ref or hashlib.sha1((platform + "|" + kb + t if platform not in ("default", PUBLIC) else kb + t).encode()).hexdigest()[:16]
    old = db.one("SELECT platform_id FROM vec_items WHERE kb=? AND ref=?", (kb, ref))
    if old and old["platform_id"] != platform:
        raise ValueError("同一编号的条目属于其他平台，拒绝覆盖")
    db.x("""INSERT INTO vec_items(kb,ref,text,label,scene,rule_id,data_source,source_case,added_by,status,created_at,expires_at,embedder,vector,meta,platform_id)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(kb, ref) DO UPDATE SET text=excluded.text, label=excluded.label, scene=excluded.scene, rule_id=excluded.rule_id,
             data_source=excluded.data_source, source_case=excluded.source_case, added_by=excluded.added_by,
             status=excluded.status, expires_at=excluded.expires_at, vector=excluded.vector, embedder=excluded.embedder, meta=excluded.meta""",
          (kb, ref, t, label, scene, rule_id, data_source, source_case, added_by, status, db.now(), expires_at, e.name, _pack(e.embed(t)),
          json.dumps(meta or {}, ensure_ascii=False), platform))
    _clear_cache()
    return db.one("SELECT id FROM vec_items WHERE kb=? AND ref=?", (kb, ref))["id"]


def set_status(item_id: int, status: str, actor: str):
    if status not in ("active", "removed"):
        raise ValueError("status 只能是 active/removed")
    if status == "active" and db.one("SELECT 1 FROM vec_items WHERE id=? AND status='removed' AND json_extract(meta,'$.invalidated')=1", (item_id,)):
        raise ValueError("案件结论已失效，不能恢复旧条目")
    cur = db.one("SELECT status, added_by FROM vec_items WHERE id=?", (item_id,))
    if not cur:
        raise ValueError("条目不存在")
    # V2 No.008：后台新增的条目（pending）必须由另一个人审核生效
    if status == "active" and cur["status"] == "pending" and cur["added_by"] == actor:
        raise ValueError("不能审核自己新增的知识库条目（需要另一人复核）")
    db.x("UPDATE vec_items SET status=?, meta=json_set(meta,'$.status_by',?) WHERE id=?", (status, actor, item_id))
    _clear_cache()


def invalidate_case(case_id: int, *, keep_kb: str = ""):
    db.x("""UPDATE vec_items SET status='removed', meta=json_set(meta,'$.invalidated',1)
            WHERE source_case=? AND kb IN ('violation','normal') AND kb!=?""", (case_id, keep_kb))
    _clear_cache()


def ingest_case(case_id: int, actor: str = "system") -> list[str]:
    """人工定案后自动入库：违规 → violation；不违规 → normal；申诉改判/人工与系统不一致 → hard / appeal。"""
    from . import labels, rules
    c = rules.get_case(case_id)
    if not c or c["kind"] not in ("report", "appeal"):
        return []
    text = "\n".join(rules._content_texts(c if c["kind"] == "report" else (rules.get_case(c["parent_case"]) or c)))
    if not tn.squash(text):
        return []
    staff = (c["decided_by"] or "").startswith("staff:")
    out = []
    # 来源：合成/评测案件标 synthetic；真实案件由人工定案 → staff_decided；有双人标注定稿时以定稿标签为准 → human_labeled
    synthetic = (c.get("data_source") or "real") == "synthetic"
    src = "synthetic" if synthetic else "staff_decided"
    if not staff:
        return []  # 只有人工定案（含申诉人工复核）才入库，系统自动结论不入库
    if c["kind"] == "appeal" and c["status"] in ("revoked", "upheld"):
        add("appeal", text + "\n申诉：" + (c["reason"] or ""), ref=f"case-{c['id']}",
            label="no_violation" if c["status"] == "revoked" else "violation", scene=c["scenario"] or "", data_source=src,
            source_case=c["id"], added_by=actor)
        out.append("appeal")
        if c["status"] == "revoked":
            add("hard", text, ref=f"case-{c['parent_case']}", label="no_violation", scene=c["scenario"] or "", data_source=src,
                source_case=c["parent_case"], added_by=actor, meta={"why": "申诉改判"})
            out.append("hard")
        return out
    lab = "violation" if c["status"] in ("executed", "upheld") else ("no_violation" if c["status"] == "dismissed" else "")
    st = labels.state(c["id"])
    if st["final"] in ("violation", "no_violation"):
        lab, src = st["final"], ("synthetic" if synthetic else "human_labeled")
    if not lab:
        return []
    if c["status"] not in ("executed", "upheld", "dismissed"):
        return []
    kb = "violation" if lab == "violation" else "normal"
    invalidate_case(c["id"], keep_kb=kb)
    add(kb, text, ref=f"case-{c['id']}", label=lab, scene=c["scenario"] or "",
        rule_id=c.get("final_rule") or "", data_source=src, source_case=c["id"], added_by=actor)
    out.append("violation" if lab == "violation" else "normal")
    sysv = labels.system_view(c)
    if sysv and sysv != "uncertain" and sysv != lab:
        add("hard", text, ref=f"case-{c['id']}", label=lab, scene=c["scenario"] or "", data_source=src, source_case=c["id"],
            added_by=actor, meta={"why": f"系统 {sysv} / 人工 {lab}"})
        out.append("hard")
    return out


def ingest_policy(knowledge_dir) -> int:
    n = 0
    for p in sorted(knowledge_dir.glob("*.md")):
        for sec in re.split(r"\n(?=## )", p.read_text(encoding="utf-8")):
            title = sec.splitlines()[0].lstrip("# ").strip() if sec.strip() else ""
            if tn.squash(sec):
                add("policy", sec, ref=f"{p.name}#{title}", data_source="policy_doc", added_by="system", meta={"file": p.name, "title": title},
                    platform=PUBLIC)
                n += 1
    return n


# ---------------- 检索 ----------------
_cache = OrderedDict()
_lock = threading.Lock()
_cache_generation = 0
_MAX_CACHED_ROWS = 24_000
_MAX_CACHE_ENTRIES = 16


def _clear_cache():
    global _cache_generation
    with _lock:
        _cache.clear()
        _cache_generation += 1


def _load(kb: str, now: str, platform: str | None) -> dict:
    ename = embedder().name
    key = kb, platform, ename
    inside_write = getattr(db._transaction, "active", False)
    with _lock:
        generation = _cache_generation
        cached = _cache.get(key) if not inside_write else None
        if cached and cached["built_at"] <= now and (not cached["expires"] or cached["expires"] >= now):
            _cache.move_to_end(key)
            return cached
    scope, args = ("", ()) if platform is None else (" AND platform_id IN (?,?)", (PUBLIC, platform))
    rows = db.q("""SELECT id, kb, ref, text, label, scene, rule_id, data_source, source_case, created_at,
                   expires_at, vector, embedder, platform_id FROM vec_items
                   WHERE kb=? AND status='active' AND (expires_at='' OR expires_at>=?)""" + scope + " ORDER BY id",
                (kb, now, *args))
    postings = defaultdict(list)
    lens = []
    for index, row in enumerate(rows):
        terms = Counter(tokens(row["text"]))
        lens.append(sum(terms.values()))
        for term, count in terms.items():
            postings[term].append((index, count))
        row["vec"] = _unpack(row.pop("vector")) if row["embedder"] == ename else None
    expires = min((row["expires_at"] for row in rows if row["expires_at"]), default="")
    idx = {"rows": rows, "postings": postings, "lens": lens, "avg": (sum(lens) / len(lens) or 1) if lens else 1,
           "built_at": now, "expires": expires}
    with _lock:
        if not inside_write and generation == _cache_generation and len(rows) <= _MAX_CACHED_ROWS:
            _cache[key] = idx
            _cache.move_to_end(key)
            while len(_cache) > _MAX_CACHE_ENTRIES or sum(len(x["rows"]) for x in _cache.values()) > _MAX_CACHED_ROWS:
                _cache.popitem(last=False)
    return idx


def reindex(kb: str | None = None) -> dict:
    """换了向量化器后，把向量不是当前向量化器算的条目重新计算（文本已是脱敏后的）。"""
    e = embedder()
    rows = db.q("SELECT id, text FROM vec_items WHERE embedder != ?" + (" AND kb=?" if kb else ""), (e.name, kb) if kb else (e.name,))
    many = getattr(e, "embed_many", None)
    vecs = many([r["text"] for r in rows]) if many and rows else [e.embed(r["text"]) for r in rows]
    for r, v in zip(rows, vecs):
        db.x("UPDATE vec_items SET vector=?, embedder=? WHERE id=?", (_pack(v), e.name, r["id"]))
    _clear_cache()
    return {"embedder": e.name, "reindexed": len(rows)}


def _bm25(idx: dict, q: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
    size = len(idx["rows"])
    scores = [0.0] * size
    for term in set(q):
        postings = idx["postings"].get(term, ())
        if not postings:
            continue
        idf = math.log(1 + (size - len(postings) + 0.5) / (len(postings) + 0.5))
        for index, count in postings:
            norm = k1 * (1 - b + b * idx["lens"][index] / idx["avg"])
            scores[index] += idf * count * (k1 + 1) / (count + norm)
    return scores


def search(query: str, kbs=KBS, k: int = 5, mode: str = "hybrid", scene: str = "", label: str = "",
           exclude_case: int | None = None, now: str | None = None, sources: tuple | None = None,
           trusted_cases: bool = False, platform: str | None = "default") -> list[dict]:
    """mode: bm25 | vector | hybrid。返回 [{kb, id, ref, text, label, scene, score, bm25, cosine, source_case, data_source}]
    V2.1：platform 指定时只返回公共知识（platform_id=''）和该平台自己的条目；None 只给管理员的全局检索用。"""
    now = now or db.now()
    text = mask_pii(query)
    qv = embedder().embed(text) if mode != "bm25" else None
    qt = tokens(text) if mode != "vector" else []
    cands = []
    trusted = {}
    if trusted_cases:
        from . import rules  # noqa: F401 - 初始化可信检索所关联的案件表

        scope, args = ("", ()) if platform is None else (" AND v.platform_id IN (?,?)", (PUBLIC, platform))
        for row in db.q("""SELECT v.id,v.kb,v.source_case,v.data_source,c.status
                           FROM vec_items v JOIN cases c ON c.id=v.source_case
                           WHERE v.status='active' AND (v.expires_at='' OR v.expires_at>=?) AND c.platform_id=v.platform_id
                             AND v.data_source IN ('staff_decided','human_labeled')
                             AND c.kind='report' AND c.decided_by LIKE 'staff:%'
                             AND c.data_source='real' AND c.status IN ('executed','upheld','dismissed')""" + scope,
                        (now, *args)):
            trusted[row["id"]] = row
    for kb in kbs:
        idx = _load(kb, now, platform)
        bm = _bm25(idx, qt) if mode in ("bm25", "hybrid") else [0.0] * len(idx["rows"])
        for r, s in zip(idx["rows"], bm):
            if scene and r["scene"] and r["scene"] != scene:
                continue
            if label and r["label"] != label:
                continue
            if exclude_case and r["source_case"] == exclude_case:
                continue
            if sources is not None and r["data_source"] not in sources:
                continue
            if trusted_cases:
                provenance = trusted.get(r["id"])
                if not provenance or r["source_case"] != provenance["source_case"] or r["data_source"] != provenance["data_source"]:
                    continue
                if r["kb"] != ("normal" if provenance["status"] == "dismissed" else "violation"):
                    continue
            c = cos(qv, r["vec"]) if (mode != "bm25" and r["vec"] is not None) else 0.0
            cands.append({"kb": kb, "id": r["id"], "ref": r["ref"], "text": r["text"][:300], "label": r["label"], "scene": r["scene"],
                          "rule_id": r["rule_id"], "source_case": r["source_case"], "data_source": r["data_source"],
                          "platform_id": r["platform_id"],
                          "bm25": round(s, 4), "cosine": round(c, 4)})
    if not cands:
        return []
    if mode == "bm25":
        cands = heapq.nlargest(k, (c for c in cands if c["bm25"] > 0), key=lambda c: c["bm25"])
        for c in cands:
            c["score"] = c["bm25"]
    elif mode == "vector":
        cands = heapq.nlargest(k, cands, key=lambda c: c["cosine"])
        for c in cands:
            c["score"] = c["cosine"]
    else:
        rb = {c["id"]: i for i, c in enumerate(sorted([c for c in cands if c["bm25"] > 0], key=lambda c: -c["bm25"]))}
        rv = {c["id"]: i for i, c in enumerate(sorted(cands, key=lambda c: -c["cosine"]))}
        for c in cands:
            c["score"] = round((1 / (60 + rb[c["id"]]) if c["id"] in rb else 0) + 1 / (60 + rv[c["id"]]), 5)
        cands.sort(key=lambda c: -c["score"])
    return cands[:k]


def signals(text: str, scene: str = "", exclude_case: int | None = None, platform: str = "default") -> dict:
    """给决策矩阵的检索信号：与违规库/正常库的最高相似度，以及前 3 条相似案例（带出处）。"""
    if not tn.squash(text):
        return {"vec_violation_sim": 0.0, "vec_normal_sim": 0.0, "vec_top": []}
    # 线上信号只用可信来源（人工定案/人工标注/政策文档）；合成和模型推断的条目不参与路由
    # V2 No.008：top_k / 检索方式 / 最低相似度 / 是否参与 读各库的生产配置（没有生产配置时与原行为一致：k=3、向量、不设下限）
    from . import kbgov
    cv, cn = kbgov.config("violation"), kbgov.config("normal")

    def _get(kb, c):
        if not c["enabled"]:
            return []
        rows = search(text, (kb,), c["top_k"], c["mode"], scene=scene, exclude_case=exclude_case, trusted_cases=True, platform=platform)
        return [r for r in rows if r["cosine"] >= c["min_sim"]]
    v, n = _get("violation", cv), _get("normal", cn)
    top = sorted(v + n, key=lambda c: -c["cosine"])[:3]
    return {"vec_violation_sim": max((c["cosine"] for c in v), default=0.0), "vec_normal_sim": max((c["cosine"] for c in n), default=0.0),
            "vec_top": [{"kb": c["kb"], "label": c["label"], "cosine": c["cosine"], "source_case": c["source_case"]} for c in top],
            "kb_config_versions": {"violation": cv["_version"], "normal": cn["_version"]}}


def stats() -> list[dict]:
    return db.q("""SELECT kb, status, COUNT(*) n, SUM(data_source='synthetic') synthetic, MAX(created_at) last
                   FROM vec_items GROUP BY kb, status ORDER BY kb""")


def listing(kb: str, q: str = "", limit: int = 200, platform: str = "") -> list[dict]:
    sql, args = "SELECT id,kb,ref,substr(text,1,300) text,label,scene,rule_id,data_source,source_case,added_by,status,created_at,expires_at,platform_id FROM vec_items WHERE kb=?", [kb]
    if platform:
        sql += " AND platform_id=?"
        args.append("" if platform == "public" else platform)
    if q:
        sql += " AND text LIKE ?"
        args.append(f"%{q}%")
    return db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))


# ---------------- 检索评测指标 ----------------
def ir_metrics(ranked_rel: list[list[int]], n_rel: list[int], k: int) -> dict:
    """ranked_rel: 每个查询返回结果的相关性（1/0）列表；n_rel: 每个查询总相关数。"""
    R = P = MRR = ND = 0.0
    q = len(ranked_rel)
    for rel, tot in zip(ranked_rel, n_rel):
        top = rel[:k]
        R += (sum(top) / min(tot, k)) if tot else 0
        P += sum(top) / k
        MRR += next((1 / (i + 1) for i, x in enumerate(rel) if x), 0)
        dcg = sum(x / math.log2(i + 2) for i, x in enumerate(top))
        idcg = sum(1 / math.log2(i + 2) for i in range(min(tot, k)))
        ND += dcg / idcg if idcg else 0
    return {f"Recall@{k}": round(R / q, 4), f"P@{k}": round(P / q, 4), "MRR": round(MRR / q, 4), f"nDCG@{k}": round(ND / q, 4)} if q else {}

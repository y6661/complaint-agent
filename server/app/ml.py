"""机器学习层（V0.6）：零第三方依赖的可解释模型 + 模型注册表。

为什么零依赖：当前运行环境没有 numpy / scikit-learn / LightGBM，安装需要下载包（要先征得同意）。
这里用纯 Python 实现同样接口的基线模型；以后装了 sklearn/LightGBM，只要实现同样的 fit/predict_proba/explain
并在注册表里换模型类型即可，路由和评测不用改。

模型：
- content  内容模型：字符 n-gram TF-IDF + 逻辑回归（一对多，多标签：每个风险类别一个头 + 「任意违规」头），Platt 校准。
- behavior 行为模型：标准化数值特征 + 逻辑回归，输出每个特征的贡献（系数 × 标准化值）。
- report   恶意举报模型：同上，特征是举报人质量和聚集特征。
- 异常/聚类：z-score 突发检测；SimHash 近似重复聚类（跨账号批量内容）。

防泄露（训练脚本强制）：按文本分组划分（同一标准化文本不跨训练/验证）；禁用已知泄露特征（违规史 prior_*、
violations_30d 这类与样本标签同源的字段）；时间特征只用参照点之前的数据（features.py 保证）。

所有模型默认 shadow：只记录分数（ml_inferences 表），不参与路由，直到在注册表里被人工切成 active 并通过评测。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter
from pathlib import Path

from . import config, db
from . import textnorm as tn

MODEL_DIR = config.DATA_DIR / "models"
LEAKY = {"prior_total", "prior_same_category", "violations_30d", "accused_status", "posted_after_ban"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ml_inferences (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, model TEXT, version TEXT, status TEXT,
  scores TEXT, top_features TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ml_case ON ml_inferences(case_id);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


def _sig(z: float) -> float:
    return 1 / (1 + math.exp(-max(-35, min(35, z))))


# ---------------- 文本向量（稀疏 TF-IDF） ----------------
def grams(text: str) -> Counter:
    s = tn.squash(text)
    c = Counter()
    for n in (1, 2, 3):
        for i in range(len(s) - n + 1):
            c[s[i:i + n]] += 1
    return c


class Tfidf:
    def __init__(self, min_df: int = 2, max_features: int = 20000):
        self.min_df, self.max_features, self.vocab, self.idf = min_df, max_features, {}, []

    def fit(self, texts: list[str]):
        df = Counter()
        for t in texts:
            df.update(set(grams(t)))
        keep = [g for g, c in df.most_common(self.max_features) if c >= self.min_df]
        self.vocab = {g: i for i, g in enumerate(keep)}
        n = len(texts)
        self.idf = [math.log((1 + n) / (1 + df[g])) + 1 for g in keep]
        return self

    def transform(self, text: str) -> dict[int, float]:
        v = {self.vocab[g]: (1 + math.log(c)) * self.idf[self.vocab[g]] for g, c in grams(text).items() if g in self.vocab}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {k: x / norm for k, x in v.items()}

    def dump(self):
        return {"vocab": list(self.vocab), "idf": self.idf}

    @classmethod
    def load(cls, d):
        t = cls()
        t.vocab = {g: i for i, g in enumerate(d["vocab"])}
        t.idf = d["idf"]
        return t


# ---------------- 逻辑回归（稀疏输入，SGD + L2） ----------------
class LR:
    def __init__(self, dim: int, l2: float = 1e-4, lr: float = 0.5, epochs: int = 12, seed: int = 7):
        self.w, self.b = [0.0] * dim, 0.0
        self.l2, self.lr, self.epochs, self.seed = l2, lr, epochs, seed
        self.platt = (1.0, 0.0)

    def raw(self, x: dict[int, float]) -> float:
        return self.b + sum(self.w[i] * v for i, v in x.items())

    def fit(self, X: list[dict], y: list[int]):
        rnd = random.Random(self.seed)
        idx = list(range(len(X)))
        pos = sum(y) or 1
        neg = (len(y) - sum(y)) or 1
        cw = {1: len(y) / (2 * pos), 0: len(y) / (2 * neg)}  # 类别不均衡加权
        for ep in range(self.epochs):
            rnd.shuffle(idx)
            eta = self.lr / (1 + ep)
            for j in idx:
                g = (_sig(self.raw(X[j])) - y[j]) * cw[y[j]]
                for i, v in X[j].items():
                    self.w[i] -= eta * (g * v + self.l2 * self.w[i])
                self.b -= eta * g
        return self

    def calibrate(self, X: list[dict], y: list[int], iters: int = 300):
        """Platt：在独立校准集上拟合 sigmoid(a*raw+b)。"""
        if len(set(y)) < 2:
            return self
        a, b = 1.0, 0.0
        zs = [self.raw(x) for x in X]
        for _ in range(iters):
            ga = gb = 0.0
            for z, t in zip(zs, y):
                p = _sig(a * z + b)
                ga += (p - t) * z
                gb += p - t
            a -= 0.05 * ga / len(zs)
            b -= 0.05 * gb / len(zs)
        self.platt = (a, b)
        return self

    def proba(self, x: dict[int, float]) -> float:
        a, b = self.platt
        return _sig(a * self.raw(x) + b)


# ---------------- 评测 ----------------
def auc(scores: list[float], y: list[int]) -> float | None:
    pos = [s for s, t in zip(scores, y) if t]
    neg = [s for s, t in zip(scores, y) if not t]
    if not pos or not neg:
        return None
    ranked = sorted(zip(scores, y))
    r, rank_sum = 1, 0.0
    i = 0
    while i < len(ranked):
        j = i
        while j < len(ranked) and ranked[j][0] == ranked[i][0]:
            j += 1
        avg = (r + r + (j - i) - 1) / 2
        rank_sum += avg * sum(t for _, t in ranked[i:j])
        r += j - i
        i = j
    return round((rank_sum - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)), 4)


def ece(scores: list[float], y: list[int], bins: int = 10) -> float | None:
    if not scores:
        return None
    tot = 0.0
    for b in range(bins):
        sel = [(s, t) for s, t in zip(scores, y) if b / bins <= s < (b + 1) / bins or (b == bins - 1 and s == 1)]
        if sel:
            tot += len(sel) / len(scores) * abs(sum(s for s, _ in sel) / len(sel) - sum(t for _, t in sel) / len(sel))
    return round(tot, 4)


def pr_at(scores: list[float], y: list[int], th: float) -> dict:
    tp = sum(s >= th and t for s, t in zip(scores, y))
    fp = sum(s >= th and not t for s, t in zip(scores, y))
    fn = sum(s < th and t for s, t in zip(scores, y))
    return {"threshold": th, "precision": round(tp / (tp + fp), 4) if tp + fp else None,
            "recall": round(tp / (tp + fn), 4) if tp + fn else None, "flagged": tp + fp}


def pick_threshold(scores, y, min_precision: float = 0.95) -> float:
    """在验证集上找满足最低精确率的最低阈值（找不到返回 1.01 = 永不触发）。"""
    for th in [x / 100 for x in range(50, 100)]:
        r = pr_at(scores, y, th)
        if r["precision"] is not None and r["precision"] >= min_precision and r["flagged"] >= 5:
            return th
    return 1.01


def group_split(text: str, salt: str = "v06") -> str:
    return "holdout" if int(hashlib.sha1((salt + "|" + tn.squash(text)).encode()).hexdigest(), 16) % 10 < 3 else "train"


# ---------------- 内容模型 ----------------
class ContentModel:
    kind = "content"

    def __init__(self):
        self.tfidf, self.heads = None, {}

    def fit(self, texts: list[str], labels: list[set[str]], heads: list[str], calib: tuple | None = None):
        self.tfidf = Tfidf().fit(texts)
        X = [self.tfidf.transform(t) for t in texts]
        for h in heads:
            m = LR(len(self.tfidf.vocab)).fit(X, [int(h in ls) for ls in labels])
            if calib:
                ct, cl = calib
                m.calibrate([self.tfidf.transform(t) for t in ct], [int(h in ls) for ls in cl])
            self.heads[h] = m
        return self

    def predict(self, text: str) -> dict[str, float]:
        x = self.tfidf.transform(text)
        return {h: round(m.proba(x), 4) for h, m in self.heads.items()}

    def explain(self, text: str, head: str = "any", n: int = 8) -> list[tuple[str, float]]:
        x = self.tfidf.transform(text)
        inv = {i: g for g, i in self.tfidf.vocab.items()}
        m = self.heads[head]
        return [(inv[i], round(m.w[i] * v, 4)) for i, v in sorted(x.items(), key=lambda kv: -abs(m.w[kv[0]] * kv[1]))[:n]]

    def dump(self):
        return {"kind": self.kind, "tfidf": self.tfidf.dump(),
                "heads": {h: {"w": {str(i): round(w, 6) for i, w in enumerate(m.w) if abs(w) > 1e-6}, "b": m.b, "platt": m.platt}
                          for h, m in self.heads.items()}}

    @classmethod
    def load(cls, d):
        cm = cls()
        cm.tfidf = Tfidf.load(d["tfidf"])
        for h, hd in d["heads"].items():
            m = LR(len(cm.tfidf.vocab))
            for i, w in hd["w"].items():
                m.w[int(i)] = w
            m.b, m.platt = hd["b"], tuple(hd["platt"])
            cm.heads[h] = m
        return cm


# ---------------- 数值特征模型（行为 / 恶意举报） ----------------
class TabularModel:
    def __init__(self, kind: str, features: list[str]):
        bad = LEAKY & set(features)
        if bad:
            raise ValueError(f"禁止使用泄露特征：{sorted(bad)}")
        self.kind, self.features, self.mu, self.sd, self.lr = kind, features, {}, {}, None

    def _x(self, f: dict) -> dict[int, float]:
        out = {}
        for i, k in enumerate(self.features):
            v = f.get(k)
            v = float(v) if isinstance(v, (int, float, bool)) and v is not None else self.mu.get(k, 0.0)  # 缺失 → 均值
            out[i] = (v - self.mu.get(k, 0.0)) / (self.sd.get(k) or 1.0)
        return out

    def fit(self, rows: list[dict], y: list[int]):
        for k in self.features:
            vals = [float(r[k]) for r in rows if isinstance(r.get(k), (int, float, bool))]
            self.mu[k] = sum(vals) / len(vals) if vals else 0.0
            self.sd[k] = math.sqrt(sum((v - self.mu[k]) ** 2 for v in vals) / len(vals)) if vals else 1.0
        self.lr = LR(len(self.features), lr=0.2, epochs=30).fit([self._x(r) for r in rows], y)
        return self

    def predict(self, f: dict) -> float:
        return round(self.lr.proba(self._x(f)), 4)

    def explain(self, f: dict) -> list[tuple[str, float]]:
        x = self._x(f)
        return sorted(((k, round(self.lr.w[i] * x[i], 4)) for i, k in enumerate(self.features)), key=lambda t: -abs(t[1]))

    def importance(self) -> list[tuple[str, float]]:
        return sorted(((k, round(self.lr.w[i], 4)) for i, k in enumerate(self.features)), key=lambda t: -abs(t[1]))

    def dump(self):
        return {"kind": self.kind, "features": self.features, "mu": self.mu, "sd": self.sd, "w": self.lr.w, "b": self.lr.b,
                "platt": self.lr.platt}

    @classmethod
    def load(cls, d):
        m = cls(d["kind"], d["features"])
        m.mu, m.sd = d["mu"], d["sd"]
        m.lr = LR(len(d["features"]))
        m.lr.w, m.lr.b, m.lr.platt = d["w"], d["b"], tuple(d["platt"])
        return m


BEHAVIOR_FEATURES = ["acct_age_days", "posts_5m", "posts_1h", "posts_24h", "posts_7d", "boards_24h", "dup_rate_24h",
                     "ext_link_posts_7d", "burst_ratio_24h", "dm_targets_7d", "entity_shared_accounts", "repeat_posts", "has_contact"]
REPORT_FEATURES = ["reporter_reports_24h", "reporter_valid_rate", "reporter_malicious", "reporter_target_concentration",
                   "reporter_credibility", "distinct_reporters_24h", "cluster_low_cred_ratio"]


# ---------------- 异常 / 聚类 ----------------
def zscores(values: dict[str, float]) -> dict[str, float]:
    vs = list(values.values())
    if len(vs) < 3:
        return {k: 0.0 for k in values}
    mu = sum(vs) / len(vs)
    sd = math.sqrt(sum((v - mu) ** 2 for v in vs) / len(vs)) or 1.0
    return {k: round((v - mu) / sd, 2) for k, v in values.items()}


def burst_anomalies(hours: int = 24, z: float = 3.0) -> list[dict]:
    """近 N 小时发帖量异常高的账号（相对全体活跃账号）。"""
    since = (__import__("datetime").datetime.now() - __import__("datetime").timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    cnt = {r["author"]: r["n"] for r in db.q("SELECT author, COUNT(*) n FROM c_posts WHERE created_at>=? GROUP BY author", (since,))}
    zs = zscores({k: float(v) for k, v in cnt.items()})
    return sorted(({"user": k, "posts": cnt[k], "z": v} for k, v in zs.items() if v >= z), key=lambda x: -x["z"])


def simhash_clusters(hours: int = 72, max_dist: int = 3, min_accounts: int = 2) -> list[dict]:
    """跨账号的近似重复内容簇（批量引流/水军）。"""
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    posts = [p for p in db.q("SELECT id, author, content FROM c_posts WHERE created_at>=?", (since,)) if len(tn.squash(p["content"])) >= 8]
    sig = [(p, tn.simhash(p["content"])) for p in posts]
    parent = list(range(len(sig)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    buckets: dict = {}
    for i, (_, h) in enumerate(sig):
        for b in range(4):
            buckets.setdefault((b, (h >> (16 * b)) & 0xFFFF), []).append(i)
    for ids in buckets.values():
        for a in range(len(ids)):
            for b in range(a + 1, min(len(ids), a + 50)):
                if tn.hamming(sig[ids[a]][1], sig[ids[b]][1]) <= max_dist:
                    parent[find(ids[a])] = find(ids[b])
    groups: dict = {}
    for i in range(len(sig)):
        groups.setdefault(find(i), []).append(sig[i][0])
    out = []
    for g in groups.values():
        accts = {p["author"] for p in g}
        if len(accts) >= min_accounts:
            out.append({"size": len(g), "accounts": sorted(accts), "posts": [p["id"] for p in g][:20]})
    return sorted(out, key=lambda x: -x["size"])


# ---------------- 注册表 ----------------
def _reg_file() -> Path:
    return MODEL_DIR / "registry.json"


def registry() -> dict:
    f = _reg_file()
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"models": {}}


def _save_reg(r: dict):
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    _reg_file().write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")


def save_model(name: str, model, meta: dict) -> str:
    """登记新版本（状态 shadow）。meta 需要：dataset（来源、哈希、条数、data_source 分布）、metrics、threshold。"""
    body = json.dumps(model.dump(), ensure_ascii=False)
    ver = db.now().replace("-", "").replace(":", "").replace(" ", "-") + "-" + hashlib.sha1(body.encode()).hexdigest()[:6]
    base, k = ver, 1
    while (MODEL_DIR / name / ver).exists():
        k += 1
        ver = f"{base}-{k}"
    d = MODEL_DIR / name / ver
    d.mkdir(parents=True, exist_ok=True)
    (d / "model.json").write_text(body, encoding="utf-8")
    (d / "meta.json").write_text(json.dumps({**meta, "version": ver, "created_at": db.now()}, ensure_ascii=False, indent=1), encoding="utf-8")
    r = registry()
    m = r["models"].setdefault(name, {"active": None, "versions": []})
    m["versions"].append({"version": ver, "status": "shadow", "created_at": db.now(), "metrics": meta.get("metrics", {}),
                          "threshold": meta.get("threshold"), "synthetic_only": meta.get("synthetic_only", False)})
    _save_reg(r)
    _loaded.clear()
    return ver


def set_status(name: str, version: str, status: str, actor: str, note: str = "") -> dict:
    """status: shadow | active | retired。active 同一模型只有一个；切 active 是人工动作，写审计。
    只用合成数据训练的版本不能切 active（合成数据只做工程验证）。"""
    if status not in ("shadow", "active", "retired"):
        raise ValueError("status 只能是 shadow/active/retired")
    r = registry()
    m = r["models"].get(name)
    v = next((x for x in (m or {}).get("versions", []) if x["version"] == version), None)
    if not v:
        raise ValueError("没有这个模型版本")
    if status == "active" and v.get("synthetic_only"):
        raise ValueError("只用合成数据训练的模型不能上线（只能影子运行）")
    if status == "active":
        for x in m["versions"]:
            if x["status"] == "active":
                x["status"] = "shadow"
        m["active"] = version
    elif m.get("active") == version:
        m["active"] = None
    v["status"] = status
    v.setdefault("history", []).append({"status": status, "by": actor, "note": note, "at": db.now()})
    _save_reg(r)
    _loaded.clear()
    return v


def rollback(name: str, actor: str) -> dict:
    """回滚：把当前 active 退回 shadow，上一个曾经 active 的版本重新上线。"""
    m = registry()["models"].get(name) or {}
    prev = [x for x in m.get("versions", []) if any(h["status"] == "active" for h in x.get("history", [])) and x["version"] != m.get("active")]
    if not prev:
        raise ValueError("没有可回滚的历史上线版本")
    return set_status(name, prev[-1]["version"], "active", actor, "回滚")


_loaded: dict = {}


def load(name: str, version: str | None = None):
    m = registry()["models"].get(name)
    if not m or not m["versions"]:
        return None, None
    version = version or m.get("active") or m["versions"][-1]["version"]
    key = (name, version)
    if key not in _loaded:
        d = json.loads((MODEL_DIR / name / version / "model.json").read_text(encoding="utf-8"))
        _loaded[key] = ContentModel.load(d) if d["kind"] == "content" else TabularModel.load(d)
    st = next(x["status"] for x in m["versions"] if x["version"] == version)
    return _loaded[key], {"version": version, "status": st}


def infer(case_id: int, f: dict, text: str) -> dict:
    """对一个案件跑全部已登记模型（active 或最新 shadow），写推理日志，返回融合用信号。模型出错不影响主流程。"""
    out = {"ml_scores": {}, "ml_behavior": None, "ml_malicious_report": None, "ml_status": {}}
    for name in ("content", "behavior", "report"):
        try:
            m, info = load(name)
        except Exception as e:  # noqa: BLE001
            out["ml_status"][name] = f"加载失败：{e}"
            continue
        if not m:
            continue
        if name == "content":
            sc = m.predict(text)
            top = m.explain(text, "any") if "any" in m.heads else []
            out["ml_scores"] = sc
        else:
            s = m.predict(f)
            sc = {"score": s}
            top = m.explain(f)[:5]
            out["ml_behavior" if name == "behavior" else "ml_malicious_report"] = s
        out["ml_status"][name] = info
        if case_id:
            db.x("INSERT INTO ml_inferences(case_id,model,version,status,scores,top_features,created_at) VALUES(?,?,?,?,?,?,?)",
                 (case_id, name, info["version"], info["status"], json.dumps(sc), json.dumps(top, ensure_ascii=False), db.now()))
    return out

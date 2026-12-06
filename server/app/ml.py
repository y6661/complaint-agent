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
import re
import threading
from collections import Counter
from pathlib import Path

from . import config, db
from . import textnorm as tn

MODEL_DIR = config.DATA_DIR / "models"
_registry_lock = threading.RLock()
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


# ---------------- 可选后端：scikit-learn / LightGBM（V1.1，装了 requirements-ml.txt 才可用） ----------------
def backends() -> dict:
    """已安装的可选库版本（读包元数据，不导入，避免为了查版本把 torch 加载进内存）。"""
    from importlib import metadata
    out = {}
    for mod, dist in (("sklearn", "scikit-learn"), ("lightgbm", "lightgbm"), ("sentence_transformers", "sentence-transformers"),
                      ("torch", "torch")):
        try:
            out[mod] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            out[mod] = None
    return out


class _Platt:
    """在校准集上把原始分数映射成概率（sigmoid 校准）。"""

    def __init__(self):
        self.a, self.b = 1.0, 0.0

    def fit(self, raw, y):
        from sklearn.linear_model import LogisticRegression
        if len(set(y)) < 2:
            return self
        lr = LogisticRegression(C=1e4).fit([[r] for r in raw], y)
        self.a, self.b = float(lr.coef_[0][0]), float(lr.intercept_[0])
        return self

    def __call__(self, r: float) -> float:
        return _sig(self.a * r + self.b)


class SkContentModel:
    """内容模型 sklearn 版：字符 1-3 gram TF-IDF（标准化文本）+ 每个头一个类别加权的逻辑回归 + Platt 校准。
    接口与 ContentModel 相同（fit / predict / explain / dump / load）。权重存 model.pkl（joblib），元数据存 model.json。"""
    kind = "content_sk"

    def __init__(self, use_emb: bool = False):
        self.vec, self.heads, self.platt = None, {}, {}
        self.emb_name = None
        if use_emb:
            from . import vectors
            self.emb_name = vectors.embedder().name
            if not self.emb_name.startswith("st:"):
                raise ValueError("没有可用的句向量模型（设置 EMBEDDER=st:<模型目录>）")

    def _X(self, texts, fit: bool = False):
        X = self.vec.fit_transform(texts) if fit else self.vec.transform(texts)
        if not self.emb_name:
            return X
        from scipy.sparse import csr_matrix, hstack
        from . import vectors
        e = vectors.embedder()
        if e.name != self.emb_name:
            raise ValueError(f"模型需要向量化器 {self.emb_name}，当前是 {e.name}")
        clean = [vectors.mask_pii(t) for t in texts]
        E = e.embed_many(clean) if hasattr(e, "embed_many") else [e.embed(t) for t in clean]
        return hstack([X, csr_matrix(E)]).tocsr()

    def fit(self, texts, labels, heads, calib=None):
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.linear_model import LogisticRegression
        self.vec = TfidfVectorizer(analyzer="char", ngram_range=(1, 3), min_df=2, sublinear_tf=True, preprocessor=tn.squash,
                                   max_features=50000)
        X = self._X(texts, fit=True)
        Xc = self._X(calib[0]) if calib else None
        for h in heads:
            y = [int(h in ls) for ls in labels]
            if len(set(y)) < 2:
                continue
            m = LogisticRegression(C=4.0, class_weight="balanced", max_iter=2000).fit(X, y)
            self.heads[h] = m
            p = _Platt()
            if calib:
                p.fit(list(m.decision_function(Xc)), [int(h in ls) for ls in calib[1]])
            self.platt[h] = p
        return self

    def predict(self, text: str) -> dict[str, float]:
        x = self._X([text])
        return {h: round(self.platt[h](float(m.decision_function(x)[0])), 4) for h, m in self.heads.items()}

    def predict_many(self, texts: list[str]) -> list[dict[str, float]]:
        X = self._X(texts)
        raw = {h: m.decision_function(X) for h, m in self.heads.items()}
        return [{h: round(self.platt[h](float(raw[h][i])), 4) for h in self.heads} for i in range(len(texts))]

    def explain(self, text: str, head: str = "any", n: int = 8):
        x = self.vec.transform([text]).tocoo()  # 只解释 n-gram 部分（句向量维度没有可读含义）
        names = self.vec.get_feature_names_out()
        w = self.heads[head].coef_[0]
        contrib = sorted(((names[j], float(w[j] * v)) for j, v in zip(x.col, x.data)), key=lambda t: -abs(t[1]))
        return [(g, round(c, 4)) for g, c in contrib[:n]]

    def dump(self):
        return {"kind": self.kind, "heads": list(self.heads), "embedder": self.emb_name, "backend": backends()}

    def save_bin(self, d: Path):
        import joblib
        joblib.dump({"vec": self.vec, "heads": self.heads, "platt": {h: (p.a, p.b) for h, p in self.platt.items()}}, d / "model.pkl")

    @classmethod
    def load(cls, d, path: Path):
        import joblib
        b = joblib.load(path / "model.pkl")  # 只加载本系统自己训练写入的文件
        m = cls()
        m.vec, m.heads, m.emb_name = b["vec"], b["heads"], d.get("embedder")
        for h, (a, c) in b["platt"].items():
            p = _Platt()
            p.a, p.b = a, c
            m.platt[h] = p
        return m


class LgbTabularModel:
    """行为 / 恶意举报模型 LightGBM 版：缺失值原生处理，SHAP 贡献做解释，Platt 校准。同样拒绝泄露特征。"""

    def __init__(self, kind: str, features: list[str]):
        bad = LEAKY & set(features)
        if bad:
            raise ValueError(f"禁止使用泄露特征：{sorted(bad)}")
        self.kind, self.features, self.booster, self.platt = kind, features, None, _Platt()

    def _row(self, f: dict) -> list:
        return [float(f[k]) if isinstance(f.get(k), (int, float, bool)) else float("nan") for k in self.features]

    def fit(self, rows, y, calib=None):
        import lightgbm as lgb
        pos = max(1, sum(y))
        self.booster = lgb.train({"objective": "binary", "learning_rate": 0.05, "num_leaves": 15, "min_data_in_leaf": 10,
                                  "scale_pos_weight": (len(y) - pos) / pos, "verbose": -1, "seed": 7},
                                 lgb.Dataset(__import__("numpy").array([self._row(r) for r in rows], dtype=float), label=y,
                                             feature_name=self.features),
                                 num_boost_round=200)
        if calib:
            self.platt.fit([self._raw(r) for r in calib[0]], calib[1])
        return self

    def _raw(self, f: dict) -> float:
        return float(self.booster.predict(__import__("numpy").array([self._row(f)], dtype=float), raw_score=True)[0])

    def predict(self, f: dict) -> float:
        return round(self.platt(self._raw(f)), 4)

    def explain(self, f: dict):
        c = self.booster.predict(__import__("numpy").array([self._row(f)], dtype=float), pred_contrib=True)[0][:-1]
        return sorted(((k, round(float(v), 4)) for k, v in zip(self.features, c)), key=lambda t: -abs(t[1]))

    def importance(self):
        g = self.booster.feature_importance("gain")
        return sorted(((k, round(float(v), 2)) for k, v in zip(self.features, g)), key=lambda t: -abs(t[1]))

    def dump(self):
        return {"kind": "tabular_lgb", "model_kind": self.kind, "features": self.features, "platt": [self.platt.a, self.platt.b],
                "backend": backends()}

    def save_bin(self, d: Path):
        self.booster.save_model(str(d / "model.lgb"))

    @classmethod
    def load(cls, d, path: Path):
        import lightgbm as lgb
        m = cls(d["model_kind"], d["features"])
        m.booster = lgb.Booster(model_file=str(path / "model.lgb"))
        m.platt.a, m.platt.b = d["platt"]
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


def burst_anomalies(hours: int = 24, z: float = 3.0, platform: str = "default") -> list[dict]:
    """近 N 小时发帖量异常高的账号（相对同一平台的全体活跃账号）。"""
    since = (__import__("datetime").datetime.now() - __import__("datetime").timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    cnt = {r["author"]: r["n"] for r in db.q("SELECT author, COUNT(*) n FROM c_posts WHERE created_at>=? AND platform_id=? GROUP BY author",
                                             (since, platform))}
    zs = zscores({k: float(v) for k, v in cnt.items()})
    return sorted(({"user": k, "posts": cnt[k], "z": v} for k, v in zs.items() if v >= z), key=lambda x: -x["z"])


def simhash_clusters(hours: int = 72, max_dist: int = 3, min_accounts: int = 2, platform: str = "default") -> list[dict]:
    """跨账号的近似重复内容簇（批量引流/水军），只在同一平台内聚类。"""
    import datetime as dt
    since = (dt.datetime.now() - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    posts = [p for p in db.q("SELECT id, author, content FROM c_posts WHERE created_at>=? AND platform_id=?", (since, platform))
             if len(tn.squash(p["content"])) >= 8]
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
    tmp = _reg_file().with_suffix(".pending")
    tmp.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_reg_file())


def save_model(name: str, model, meta: dict) -> str:
    """登记新版本（状态 shadow）。meta 需要：dataset（来源、哈希、条数、data_source 分布）、metrics、threshold。"""
    with _registry_lock:
        return _save_model(name, model, meta)


def _save_model(name: str, model, meta: dict) -> str:
    body = json.dumps(model.dump(), ensure_ascii=False)
    ver = db.now().replace("-", "").replace(":", "").replace(" ", "-") + "-" + hashlib.sha1(body.encode()).hexdigest()[:6]
    base, k = ver, 1
    while (MODEL_DIR / name / ver).exists():
        k += 1
        ver = f"{base}-{k}"
    d = MODEL_DIR / name / ver
    d.mkdir(parents=True, exist_ok=True)
    (d / "model.json").write_text(body, encoding="utf-8")
    if hasattr(model, "save_bin"):
        model.save_bin(d)
    files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in d.iterdir() if p.is_file()}
    manifest = {**meta, "version": ver, "created_at": db.now(), "files": files}
    (d / "meta.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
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
    with _registry_lock:
        return _set_status(name, version, status, actor, note)


def _set_status(name: str, version: str, status: str, actor: str, note: str):
    if status not in ("shadow", "active", "retired"):
        raise ValueError("status 只能是 shadow/active/retired")
    r = registry()
    m = r["models"].get(name)
    v = next((x for x in (m or {}).get("versions", []) if x["version"] == version), None)
    if not v:
        raise ValueError("没有这个模型版本")
    if status == "active" and v.get("synthetic_only"):
        raise ValueError("只用合成数据训练的模型不能上线（只能影子运行）")
    if status == "active" and config.strict() and not _eligible(MODEL_DIR / name / version, v):
        raise ValueError("生效版本需要批准的真实时间外评测与制品清单")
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


def _manifest(path: Path) -> tuple[dict, str]:
    fn = path / "meta.json"
    if not fn.is_file():
        return {}, ""
    raw = fn.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _eligible(path: Path, version: dict) -> bool:
    meta, manifest_hash = _manifest(path)
    dataset = meta.get("dataset") or {}
    evaluation = meta.get("evaluation") or {}
    approved = set(config.env("MODEL_APPROVED_MANIFESTS").split(","))
    return bool(manifest_hash and manifest_hash in approved and version.get("synthetic_only") is False
                and meta.get("synthetic_only") is False
                and dataset.get("source") == "verified_real"
                and re.fullmatch(r"[a-f0-9]{64}", dataset.get("sha256") or "")
                and evaluation.get("temporal_holdout") is True and evaluation.get("passed") is True
                and (meta.get("files") or {}).get("model.json"))


def load(name: str, version: str | None = None):
    m = registry()["models"].get(name)
    if not m or not m["versions"]:
        return None, None
    active = next((v for v in m["versions"] if v["version"] == m.get("active") and v["status"] == "active"), None)
    item = (next((v for v in m["versions"] if v["version"] == version), None) if version else
            active or next((v for v in reversed(m["versions"]) if v["status"] == "shadow"), None))
    if not item or item["status"] == "retired":
        return None, None
    version = item["version"]
    path = MODEL_DIR / name / version
    meta, fingerprint = _manifest(path)
    eligible = item is active and _eligible(path, item)
    key = (name, version, fingerprint)
    if key not in _loaded:
        d = json.loads((path / "model.json").read_text(encoding="utf-8"))
        files = meta.get("files") or {}
        binary = {"content_sk": "model.pkl", "tabular_lgb": "model.lgb"}.get(d["kind"])
        if binary and binary not in files:
            raise ValueError("二进制模型缺少制品哈希")
        for filename in ["model.json"] + ([binary] if binary else []):
            if filename in files and hashlib.sha256((path / filename).read_bytes()).hexdigest() != files[filename]:
                raise ValueError("模型文件与制品清单不匹配")
        if d["kind"] == "content_sk":
            _loaded[key] = SkContentModel.load(d, path)
        elif d["kind"] == "tabular_lgb":
            _loaded[key] = LgbTabularModel.load(d, path)
        else:
            _loaded[key] = ContentModel.load(d) if d["kind"] == "content" else TabularModel.load(d)
    return _loaded[key], {"version": version, "status": item["status"], "eligible": eligible}


def _canary_version(name: str, case_id: int) -> str | None:
    """V2 No.007：生命周期里该模型有灰度版本、且本案落在灰度比例内 → 用灰度版本推理。
    灰度版本的分数只有在满足生效资格（批准的真实时间外评测与制品清单）且是注册表 active 时才进入 enforced；
    否则和影子一样只记录。"""
    try:
        from . import lifecycle
        c = lifecycle.canary("model", name)
        if c and case_id and lifecycle.in_canary(str(case_id), c["canary_percent"], f"model:{name}"):
            return c["spec"].get("ml_version")
    except Exception:  # noqa: BLE001
        return None
    return None


def infer(case_id: int, f: dict, text: str) -> dict:
    """对一个案件跑全部已登记模型（active 或最新 shadow），写推理日志，返回融合用信号。模型出错不影响主流程。"""
    out = {"ml_scores": {}, "ml_behavior": None, "ml_malicious_report": None, "ml_status": {}, "enforced": {}}
    for name in ("content", "behavior", "report"):
        try:
            m, info = load(name, _canary_version(name, case_id))
            if not m:
                continue
            if name == "content":
                sc = m.predict(text)
                top = m.explain(text, "any") if "any" in m.heads else []
                field, value = "ml_scores", sc
            else:
                s = m.predict(f)
                sc = {"score": s}
                top = m.explain(f)[:5]
                field, value = ("ml_behavior" if name == "behavior" else "ml_malicious_report"), s
        except Exception:
            out["ml_status"][name] = "模型加载或推理失败"
            continue
        out[field] = value
        if info["eligible"]:
            out["enforced"][field] = value
        out["ml_status"][name] = info
        if case_id:
            db.x("INSERT INTO ml_inferences(case_id,model,version,status,scores,top_features,created_at) VALUES(?,?,?,?,?,?,?)",
                 (case_id, name, info["version"], info["status"], json.dumps(sc), json.dumps(top, ensure_ascii=False), db.now()))
    return out

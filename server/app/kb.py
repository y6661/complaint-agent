"""知识库检索。

不依赖向量库：把 knowledge/*.md 按二级标题切块，用中文字符二元组（bigram）做 BM25 打分。
几十到几百条规则的规模下，效果和速度都够用；以后量大了可以换成向量检索，接口不变。
客服在后台提交的「纠错答案」也作为知识条目参与检索，并且加权优先。
"""
from __future__ import annotations

import math
import re
import threading
from collections import Counter
from dataclasses import dataclass

from . import config, db


@dataclass
class Chunk:
    id: str
    source: str
    title: str
    text: str
    boost: float = 1.0
    platform: str = ""   # V2.1：'' = 公共政策知识；客服纠错属于提出问题的用户所在平台


_STOP = set("的了是我你他她它们在和与或也就都而及吗呢吧啊呀么怎么什么请问一个这个那个可以")


def tokens(text: str) -> list[str]:
    text = text.lower()
    out = []
    for seg in re.findall(r"[a-z0-9]+|[一-鿿]+", text):
        if seg[0].isascii():
            out.append(seg)
            continue
        chars = [c for c in seg if c not in _STOP] or list(seg)
        out.extend(chars)
        out.extend(a + b for a, b in zip(chars, chars[1:]))
    return out


class Index:
    def __init__(self):
        self.lock = threading.Lock()
        self.chunks: list[Chunk] = []
        self.reload()

    def _load_files(self) -> list[Chunk]:
        chunks = []
        for f in sorted(config.KNOWLEDGE_DIR.glob("*.md")):
            text = f.read_text(encoding="utf-8")
            doc_title = (re.search(r"^# (.+)$", text, re.M) or [None, f.stem])[1]
            parts = re.split(r"^## ", text, flags=re.M)
            for i, part in enumerate(parts[1:], 1):
                head, _, body = part.partition("\n")
                chunks.append(Chunk(f"{f.stem}#{i}", f.name, f"{doc_title} / {head.strip()}", body.strip()))
        return chunks

    def _load_corrections(self) -> list[Chunk]:
        db.add_columns("corrections", {"platform_id": "TEXT DEFAULT 'default'"})
        rows = db.q("SELECT * FROM corrections WHERE enabled=1")
        return [Chunk(f"correction#{r['id']}", "客服纠错", f"常见问题：{r['question'][:40]}",
                      f"问：{r['question']}\n答：{r['answer']}", boost=1.6, platform=r["platform_id"] or "default") for r in rows]

    def reload(self):
        chunks = self._load_files() + self._load_corrections()
        docs = [Counter(tokens(c.title + " " + c.text)) for c in chunks]
        df = Counter()
        for d in docs:
            df.update(d.keys())
        with self.lock:
            self.chunks, self.docs, self.df = chunks, docs, df
            self.avgdl = sum(sum(d.values()) for d in docs) / max(len(docs), 1)

    def search(self, query: str, k: int = 4, *, include_corrections: bool = True,
               platform: str | None = "default") -> list[tuple[float, Chunk]]:
        """platform：只检索公共政策 + 该平台的客服纠错；None 只给管理员的全局检索用。"""
        qt = Counter(tokens(query))
        with self.lock:
            pairs = zip(self.chunks, self.docs)
            n, df, avgdl = len(self.chunks), self.df, self.avgdl
            if not include_corrections or (platform is not None and any(c.platform not in ("", platform) for c in self.chunks)):
                policy = [(c, d) for c, d in pairs if (include_corrections or c.source != "客服纠错")
                          and (platform is None or c.platform in ("", platform))]
                n = len(policy)
                df = Counter(term for _, doc in policy for term in doc)
                avgdl = sum(sum(doc.values()) for _, doc in policy) / max(n, 1)
                pairs = iter(policy)
            scored = []
            for c, d in pairs:
                dl = sum(d.values())
                s = 0.0
                for t in qt:
                    f = d.get(t, 0)
                    if not f:
                        continue
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * dl / avgdl))
                if s > 0:
                    scored.append((s * c.boost, c))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]


INDEX = Index()

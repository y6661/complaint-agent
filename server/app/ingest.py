"""V2 Batch 2：只读论坛数据接入 + 举报数据标准化。

数据流：连接器只读拉取 → to_standard 统一字段 → validate 校验 → privacy 脱敏/假名化 → 去重 → 写入 ingest_records。

边界（不可放宽）：
- 连接器只有 fetch（读），HTTP 连接器只发 GET、只访问白名单路径，凭据从环境变量读取、不落库、不写日志。
- 导入的历史举报只进 ingest_* 表，用于人工标注、数据集和离线评测：
  不建案件、不进向量库、不参与去重复用规则、不进主决策流程，更不会触发任何处罚。
- 原文不落库；外部举报编号、账号都只存假名。
- 同一来源同一编号再次导入时跳过，不覆盖已有记录（历史数据不可擅自覆盖）。
- data_source 由导入方显式声明：synthetic（合成/演示）或 real（真实论坛）。默认 synthetic，宁可低估不可冒充真实。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import urllib.parse
import urllib.request
from pathlib import Path

from . import config, db, privacy
from . import textnorm as tn

SCHEMA_VERSION = "report-std-1"
DATA_SOURCES = ("synthetic", "real")
TARGET_TYPES = ("post", "comment", "message", "account")
SOURCE_LABELS = ("violation", "no_violation", "uncertain", "")
MAX_TEXT = 5000
MAX_CONTEXT = 30

# 样本 / 外部场景名 → 内部场景（与 tests/eval_samples.SCENE_MAP 同口径）
SCENE_MAP = {"harassment": "harassment", "abuse": "harassment", "moderator_dispute": "harassment", "insult": "harassment",
             "threat": "threat", "doxxing": "privacy", "privacy": "privacy", "ad": "spam", "spam": "spam",
             "plagiarism": "copyright", "copyright": "copyright", "porn": "porn", "fraud": "fraud", "scam": "fraud",
             "misinfo": "rumor", "rumor": "rumor", "impersonate": "impersonate"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, connector TEXT, data_source TEXT, actor TEXT,
  started_at TEXT, finished_at TEXT DEFAULT '', status TEXT DEFAULT 'running', stats TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS ingest_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, source TEXT, external_ref TEXT, data_source TEXT,
  schema_version TEXT, reported_at TEXT, scene TEXT DEFAULT '', reason TEXT DEFAULT '', target_type TEXT,
  reporter_pid TEXT DEFAULT '', accused_pid TEXT DEFAULT '', text TEXT, context TEXT DEFAULT '[]', edits TEXT DEFAULT '[]',
  source_label TEXT DEFAULT '', content_key TEXT, simhash TEXT DEFAULT '',
  status TEXT DEFAULT 'valid',          -- valid 可标注 | duplicate 重复 | quarantined 脱敏残留待人工处理
  dup_of INTEGER, issues TEXT DEFAULT '[]', created_at TEXT,
  UNIQUE(source, external_ref)
);
CREATE INDEX IF NOT EXISTS idx_ingest_status ON ingest_records(status, data_source);
CREATE INDEX IF NOT EXISTS idx_ingest_key ON ingest_records(source, content_key);
CREATE TABLE IF NOT EXISTS ingest_rejects (
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, source TEXT, external_ref TEXT, errors TEXT, created_at TEXT
);
"""
with db._lock:
    db._db.executescript(SCHEMA)
    db._db.commit()


# ---------------- 连接器（只读） ----------------
class Connector:
    """所有连接器只实现读取。name 进入假名盐值，换来源名会得到不同假名。"""
    name = "base"
    kind = "base"
    data_source = "synthetic"

    def fetch(self, limit: int = 500) -> list[dict]:
        raise NotImplementedError


class FileConnector(Connector):
    """从 JSONL 文件导入（标准格式，或评估样本的格式 B）。"""
    kind = "file"

    def __init__(self, path: str | Path, data_source: str = "synthetic", name: str = ""):
        if data_source not in DATA_SOURCES:
            raise ValueError("data_source 只能是 synthetic 或 real")
        self.path, self.data_source = Path(path), data_source
        self.name = name or f"file:{self.path.name}"

    def fetch(self, limit: int = 500) -> list[dict]:
        out = []
        with open(self.path, encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if len(out) >= limit:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    row = {"_parse_error": f"第 {i + 1} 行不是合法 JSON"}
                if isinstance(row, dict):
                    row.setdefault("_line", i + 1)
                out.append(row)
        return out


class MockConnector(FileConnector):
    """演示用模拟论坛举报（mockdata/forum_reports.jsonl，全部为编写的合成数据）。"""
    kind = "mock"

    def __init__(self):
        super().__init__(config.SERVER_DIR / "mockdata" / "forum_reports.jsonl", "synthetic", "mock-forum")


class ReadOnlyHttpConnector(Connector):
    """真实论坛只读接口。

    接口约定（论坛侧实现）：GET {base}/reports?cursor=&limit= → {"items": [标准格式记录...], "next_cursor": "..."}。
    - 只发 GET，只允许 ALLOWED_PATHS；凭据用 Authorization: Bearer，从环境变量 FORUM_READONLY_TOKEN 读取，不落库。
    - 生产环境要求 https。没有配置 FORUM_API_BASE 时不可用。
    - transport 可注入（测试用），签名 transport(url, headers) -> dict。
    """
    kind = "http"
    data_source = "real"
    ALLOWED_PATHS = ("/reports",)

    def __init__(self, base_url: str = "", token: str = "", transport=None, name: str = ""):
        self.base = (base_url or config.env("FORUM_API_BASE")).rstrip("/")
        self._token = token or config.env("FORUM_READONLY_TOKEN")
        if not self.base:
            raise ValueError("没有配置 FORUM_API_BASE，真实论坛接入未启用")
        u = urllib.parse.urlparse(self.base)
        local = u.hostname in ("localhost", "127.0.0.1", "::1")
        if u.scheme != "https" and not (u.scheme == "http" and local and config.APP_ENV == "development"):
            raise ValueError("论坛接口必须使用 https")
        self.name = name or f"forum:{u.hostname}"
        self._transport = transport or self._urllib

    @staticmethod
    def _urllib(url: str, headers: dict) -> dict:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - 地址来自运维配置
            return json.loads(resp.read().decode("utf-8"))

    def get(self, path: str, params: dict) -> dict:
        if path not in self.ALLOWED_PATHS:
            raise PermissionError(f"只读连接器不允许访问 {path}")
        url = self.base + path + "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        return self._transport(url, headers)

    def request(self, method: str, path: str, **_):
        """任何写操作一律拒绝（防止误把连接器当写接口用）。"""
        if method.upper() != "GET":
            raise PermissionError("论坛连接器是只读的，禁止 " + method.upper())
        return self.get(path, _.get("params") or {})

    def fetch(self, limit: int = 500) -> list[dict]:
        out, cursor = [], ""
        while len(out) < limit:
            page = self.get("/reports", {"cursor": cursor, "limit": min(100, limit - len(out))})
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list) or not items:
                break
            out.extend(items)
            cursor = page.get("next_cursor") or ""
            if not cursor:
                break
        return out[:limit]


# ---------------- 标准化与校验 ----------------
def _time(v) -> str:
    s = str(v or "").strip().replace("T", " ").replace("/", "-")
    s = s.split("+")[0].rstrip("Z")
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return dt.datetime.strptime(s[:n], fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return ""


def _label(v) -> str:
    s = str(v or "").strip().lower()
    if s in ("violation", "违规", "1", "true", "yes"):
        return "violation"
    if s in ("no_violation", "不违规", "0", "false", "no", "none"):
        return "no_violation"
    if s in ("uncertain", "undecidable", "无法判断", "判断不了"):
        return "uncertain"
    return ""


def to_standard(raw: dict) -> dict:
    """把一条原始记录统一成标准结构（仍是原文，尚未脱敏）。支持标准格式与评估样本格式 B。"""
    if isinstance(raw.get("reported_user"), dict) and isinstance(raw.get("content"), list):
        acc = raw["reported_user"].get("name") or ""
        rep = (raw.get("reporter") or {}).get("name") or ""
        items = [c for c in raw["content"] if isinstance(c, dict)]
        target = [c for c in items if c.get("author") == acc] or items[-1:]
        t = target[-1] if target else {}
        return {
            "external_id": str(raw.get("id") or ""),
            "reported_at": raw.get("reported_at") or raw.get("time") or t.get("time") or "",
            "reporter": rep, "accused": acc,
            "target_type": {"dm": "message", "post": "post"}.get(t.get("type"), "comment"),
            "target_text": "\n".join(str(c.get("text") or c.get("content") or "") for c in target),
            "context": [{"author": c.get("author", ""), "time": c.get("time", ""), "text": str(c.get("text") or c.get("content") or "")}
                        for c in items if c not in target],
            "edits": [str(e.get("before") or "") for e in raw.get("edit_history") or [] if isinstance(e, dict)],
            "reason": str(raw.get("reason") or raw.get("report_reason") or ""),
            "scene": str(raw.get("scene") or raw.get("scenario") or ""),
            "source_label": raw.get("label") if "label" in raw else raw.get("source_label", ""),
        }
    return {
        "external_id": str(raw.get("external_id") or raw.get("id") or ""),
        "reported_at": raw.get("reported_at") or raw.get("created_at") or "",
        "reporter": str(raw.get("reporter") or ""), "accused": str(raw.get("accused") or raw.get("reported_user") or ""),
        "target_type": str(raw.get("target_type") or "comment"),
        "target_text": raw.get("target_text") if isinstance(raw.get("target_text"), str) else str(raw.get("content") or ""),
        "context": [c if isinstance(c, dict) else {"author": "", "text": str(c)} for c in raw.get("context") or []],
        "edits": [str(e.get("content", "") if isinstance(e, dict) else e) for e in raw.get("edits") or []],
        "reason": str(raw.get("reason") or ""),
        "scene": str(raw.get("scene") or ""),
        "source_label": raw.get("source_label", ""),
    }


def validate(std: dict) -> list[str]:
    errs = []
    if not std["external_id"]:
        errs.append("缺少举报编号 external_id")
    if not _time(std["reported_at"]):
        errs.append("举报时间 reported_at 缺失或格式不对")
    if not std["accused"]:
        errs.append("缺少被举报账号 accused")
    if std["target_type"] not in TARGET_TYPES:
        errs.append(f"target_type 只能是 {'/'.join(TARGET_TYPES)}")
    elif std["target_type"] == "account":
        errs.append("账号类举报没有可标注的内容证据，不接入")
    if std["target_type"] != "account" and not str(std["target_text"]).strip():
        errs.append("被举报内容为空")
    if len(str(std["target_text"])) > MAX_TEXT:
        errs.append(f"被举报内容超过 {MAX_TEXT} 字")
    if std["scene"] and std["scene"] not in SCENE_MAP:
        errs.append(f"未知场景 {std['scene'][:20]}")
    if _label(std["source_label"]) == "" and str(std["source_label"] or "").strip():
        errs.append("平台原始结论 source_label 无法识别")
    return errs


def _accounts(std: dict) -> set[str]:
    return {a for a in (std["reporter"], std["accused"], *(str(c.get("author") or "") for c in std["context"])) if a}


def _masked(std: dict, source: str, names: dict[str, str]) -> dict:
    """脱敏 + 假名化。names 是本批次出现过的全部账号 → 假名：正文里提到这些账号名也换成假名。
    本批次没出现过的第三方账号名无法识别，只有 @提及 会被统一替换（已知限制，见 docs/BATCH2_DATA.md）。"""
    ctx = [{"author": names.get(str(c.get("author") or ""), ""), "time": _time(c.get("time")),
            "text": privacy.mask(str(c.get("text") or c.get("content") or ""), names)[:MAX_TEXT]}
           for c in std["context"][:MAX_CONTEXT]]
    return {
        "reported_at": _time(std["reported_at"]),
        "reporter_pid": names.get(std["reporter"], ""), "accused_pid": names.get(std["accused"], ""),
        "text": privacy.mask(std["target_text"], names), "context": ctx,
        "edits": [privacy.mask(e, names) for e in std["edits"] if e.strip()][:MAX_CONTEXT],
        "reason": privacy.mask(std["reason"], names)[:500],
        "scene": SCENE_MAP.get(std["scene"], ""), "target_type": std["target_type"],
        "source_label": _label(std["source_label"]),
    }


def content_key(target_type: str, text: str, context: list[dict] | None = None, edits: list[str] | None = None) -> str:
    """去重键：被举报内容 + 上下文 + 编辑历史都相同才算重复举报。
    只是被举报文本相同、上下文不同的记录仍是两条样本（结论可能不同）；数据集划分按文本分组，不会因此泄漏。"""
    ctx = "\n".join(tn.squash(c.get("text", "")) for c in context or []) + "|" + "\n".join(tn.squash(e) for e in edits or [])
    return target_type + ":" + (tn.content_hash(text) or "empty") + ":" + hashlib.sha1(ctx.encode()).hexdigest()[:12]


# ---------------- 入库 ----------------
def run(connector: Connector, actor: str, limit: int = 500) -> dict:
    """执行一次只读导入，返回批次统计。"""
    if connector.data_source not in DATA_SOURCES:
        raise ValueError("连接器 data_source 不合法")
    source = connector.name
    bid = db.x("INSERT INTO ingest_batches(source,connector,data_source,actor,started_at) VALUES(?,?,?,?,?)",
               (source, connector.kind, connector.data_source, actor, db.now()))
    stats = {"fetched": 0, "valid": 0, "duplicate": 0, "quarantined": 0, "rejected": 0, "skipped_existing": 0}
    try:
        rows = connector.fetch(limit)
    except Exception as e:  # noqa: BLE001 - 记录失败原因，不暴露凭据
        db.x("UPDATE ingest_batches SET status='failed', finished_at=?, stats=? WHERE id=?",
             (db.now(), json.dumps({**stats, "error": type(e).__name__ + ": " + str(e)[:200]}, ensure_ascii=False), bid))
        raise
    stats["fetched"] = len(rows)
    names: dict[str, str] = {}
    for raw in rows:
        if isinstance(raw, dict) and not raw.get("_parse_error"):
            try:
                names.update({a: privacy.pseudonym(source, a) for a in _accounts(to_standard(raw))})
            except (AttributeError, TypeError):
                pass
    for raw in rows:
        if not isinstance(raw, dict) or raw.get("_parse_error"):
            stats["rejected"] += 1
            db.x("INSERT INTO ingest_rejects(batch_id,source,external_ref,errors,created_at) VALUES(?,?,?,?,?)",
                 (bid, source, "", json.dumps([raw.get("_parse_error") if isinstance(raw, dict) else "不是对象"], ensure_ascii=False),
                  db.now()))
            continue
        try:
            std = to_standard(raw)
        except (AttributeError, TypeError):
            std = None
        if std is None:
            stats["rejected"] += 1
            db.x("INSERT INTO ingest_rejects(batch_id,source,external_ref,errors,created_at) VALUES(?,?,?,?,?)",
                 (bid, source, "", json.dumps(["字段类型不对"], ensure_ascii=False), db.now()))
            continue
        ref = privacy.pseudonym(source, std["external_id"], "r_") if std["external_id"] else ""
        errs = validate(std)
        if errs:
            stats["rejected"] += 1
            db.x("INSERT INTO ingest_rejects(batch_id,source,external_ref,errors,created_at) VALUES(?,?,?,?,?)",
                 (bid, source, ref, json.dumps(errs, ensure_ascii=False), db.now()))
            continue
        if db.one("SELECT 1 FROM ingest_records WHERE source=? AND external_ref=?", (source, ref)):
            stats["skipped_existing"] += 1
            continue
        m = _masked(std, source, names)
        key = content_key(m["target_type"], m["text"], m["context"], m["edits"])
        issues = [f"脱敏后仍含{k}" for k in privacy.residual(
            "\n".join([m["text"], m["reason"], *m["edits"], *(c["text"] for c in m["context"])]))]
        first = db.one("SELECT id FROM ingest_records WHERE source=? AND content_key=? AND status!='duplicate' ORDER BY id LIMIT 1",
                       (source, key))
        status = "quarantined" if issues else "duplicate" if first else "valid"
        stats[status] += 1
        db.x("""INSERT INTO ingest_records(batch_id,source,external_ref,data_source,schema_version,reported_at,scene,reason,
                  target_type,reporter_pid,accused_pid,text,context,edits,source_label,content_key,simhash,status,dup_of,issues,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             (bid, source, ref, connector.data_source, SCHEMA_VERSION, m["reported_at"], m["scene"], m["reason"], m["target_type"],
              m["reporter_pid"], m["accused_pid"], m["text"], json.dumps(m["context"], ensure_ascii=False),
              json.dumps(m["edits"], ensure_ascii=False), m["source_label"], key, format(tn.simhash(m["text"]), "016x"),
              status, first["id"] if first and not issues else None, json.dumps(issues, ensure_ascii=False), db.now()))
    db.x("UPDATE ingest_batches SET status='done', finished_at=?, stats=? WHERE id=?", (db.now(), json.dumps(stats), bid))
    return {"batch_id": bid, "source": source, "data_source": connector.data_source, **stats}


def record(rid: int) -> dict | None:
    r = db.one("SELECT * FROM ingest_records WHERE id=?", (rid,))
    if r:
        for k in ("context", "edits", "issues"):
            r[k] = json.loads(r[k] or "[]")
    return r


def batches(limit: int = 50) -> list[dict]:
    rows = db.q("SELECT * FROM ingest_batches ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["stats"] = json.loads(r["stats"] or "{}")
    return rows


def records(status: str = "", limit: int = 100) -> list[dict]:
    sql = "SELECT id,batch_id,source,data_source,reported_at,scene,target_type,status,dup_of,text,issues FROM ingest_records"
    args: tuple = ()
    if status:
        sql, args = sql + " WHERE status=?", (status,)
    rows = db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
    for r in rows:
        r["issues"] = json.loads(r["issues"] or "[]")
    return rows


def imports_dir() -> Path:
    """后台只能从这个目录选文件导入，避免任意读取服务器文件。"""
    d = config.DATA_DIR / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def connector_for(kind: str, file: str = "", data_source: str = "synthetic") -> Connector:
    if kind == "mock":
        return MockConnector()
    if kind == "file":
        base = imports_dir().resolve()
        p = (base / file).resolve()
        if not file or p.parent != base or not p.is_file() or p.suffix != ".jsonl":
            raise ValueError("只能导入 data/imports/ 目录下的 .jsonl 文件")
        return FileConnector(p, data_source)
    if kind == "http":
        return ReadOnlyHttpConnector()
    raise ValueError("未知连接器")

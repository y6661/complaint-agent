"""V2 Batch 2：入库脱敏与账号假名化。

外部论坛数据进入本系统时原文不落库：
- 文本先走 vectors.mask_pii（证件号 / 手机号 / 邮箱 / 微信号 / QQ 号），再补银行卡号、IP、@提及；
- 账号一律换成假名 u_xxxxxxxxxxxx（HMAC-SHA256，密钥只在本机），同一来源同一账号得到同一假名，便于做账号维度统计，
  但不能从假名反推账号；
- 文本里出现的本条记录相关账号名也替换成对应假名；
- residual() 对脱敏后的文本再扫一遍，仍能命中个人信息模式的记录进隔离区，不进标注和数据集。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets

from . import config, vectors

_EXTRA = [
    ("银行卡号", re.compile(r"(?<!\d)\d{4}(?:[ -]?\d{4}){3}(?:[ -]?\d{1,3})?(?!\d)"), "[银行卡号]"),
    ("IP", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), "[IP]"),
    ("提及", re.compile(r"@(?!u_[0-9a-f]{12}(?![0-9a-f]))[\w一-鿿-]{1,30}"), "@[用户]"),
]
# 检测用：与 vectors._MASKS 同口径，外加上面的补充模式
_DETECT = [
    ("证件号", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("邮箱", re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("微信号", re.compile(r"(?:微信|加微信|vx|VX|wx|WX|[Vv]信|加[Vv])\s*(?:号)?\s*[:：]?\s*[A-Za-z][\w-]{5,19}")),
    ("QQ号", re.compile(r"(?:QQ|qq|扣扣)\s*(?:群|号)?\s*[:：]?\s*\d{5,11}")),
    *[(kind, pat) for kind, pat, _ in _EXTRA if kind != "提及"],
]
_KEY_FILE = "pseudonym.key"


def _key() -> bytes:
    """假名化密钥：优先环境变量 PSEUDONYM_KEY；否则在数据目录生成一次并保存（不进仓库）。"""
    k = config.env("PSEUDONYM_KEY")
    if k:
        if len(k) < 16:
            raise RuntimeError("PSEUDONYM_KEY 至少 16 个字符")
        return k.encode()
    fn = config.DATA_DIR / _KEY_FILE
    if not fn.exists():
        fn.write_text(secrets.token_hex(32))
    return fn.read_text().strip().encode()


def pseudonym(source: str, account: str, prefix: str = "u_") -> str:
    account = (account or "").strip()
    if not account:
        return ""
    return prefix + hmac.new(_key(), f"{source}|{account}".encode(), hashlib.sha256).hexdigest()[:12]


def mask(text: str, names: dict[str, str] | None = None) -> str:
    """脱敏一段文本。names：{原账号名: 假名}，较长的名字先替换，避免短名把长名切开。"""
    t = text or ""
    for raw in sorted(names or {}, key=len, reverse=True):
        if len(raw) >= 2:
            t = t.replace("@" + raw, "@" + names[raw]).replace(raw, names[raw])
    t = vectors.mask_pii(t)
    for _, pat, rep in _EXTRA:
        t = pat.sub(rep, t)
    return t


def residual(text: str) -> list[str]:
    """脱敏后仍命中的个人信息类型（应为空）。"""
    return sorted({kind for kind, pat in _DETECT if pat.search(text or "")})

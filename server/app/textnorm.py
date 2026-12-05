"""文本标准化与实体抽取（V0.3）。

原则：原文永远保留作证据，标准化结果只用于匹配、特征和检索，不覆盖原文。
不依赖第三方库：Unicode 归一化用标准库 unicodedata；简繁体、谐音变体用内置小词表（可在风险资产库里扩充）。
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

VERSION = "textnorm-1"

# 常见繁体 → 简体（论坛风险场景高频字，够用即可；完整转换可接 OpenCC）
_T2S = str.maketrans(
    "們個為這來說對時會後還沒麼點樣號碼們聯係繫寶貝購買賣價錢銀轉帳賬戶戶費隱私資訊訊騙詐騙賺錢網址連結鏈結圖貼發處罰帳號電話簡單開門無關係殺個體與網絡傳廣告優惠團購領紅包裝備請問題給獎勵現場線導師專業認證",
    "们个为这来说对时会后还没么点样号码们联系系宝贝购买卖价钱银转账账户户费隐私资讯讯骗诈骗赚钱网址连结链结图贴发处罚账号电话简单开门无关系杀个体与网络传广告优惠团购领红包装备请问题给奖励现场线导师专业认证")

# 谐音、拆字、变体 → 规范写法（只用于匹配）
VARIANTS = [
    (r"[薇威徽]信|微[^\w\s]?信|v\s*信|V\s*信|wei\s*xin|weixin|vx|VX|Vx|vX|wx|WX|威[^\w]?x", "微信"),
    (r"扣扣|企鹅号?|q\s*q|Q\s*Q", "QQ"),
    (r"加\s*[vV薇威]", "加微信"),
    (r"[tT]\s*[gG]|电报|飞机号", "telegram"),
    (r"幼[^\w\s]?女|萝[^\w\s]?莉", "萝莉"),
    (r"刷\s*单", "刷单"),
    (r"兼\s*职", "兼职"),
    (r"返\s*利", "返利"),
]
_CN_DIGITS = {"零": "0", "〇": "0", "一": "1", "幺": "1", "壹": "1", "二": "2", "贰": "2", "两": "2", "三": "3", "叁": "3",
              "四": "4", "肆": "4", "五": "5", "伍": "5", "六": "6", "陆": "6", "七": "7", "柒": "7", "八": "8", "捌": "8",
              "九": "9", "玖": "9"}
_CIRCLED = {chr(0x2460 + i): str(i + 1) for i in range(9)}  # ①-⑨
_ZERO_WIDTH = re.compile(r"[​-‏⁠-⁤﻿­]")


def normalize(text: str) -> str:
    """匹配用标准化：NFKC（全角转半角、兼容字符）、去零宽字符、繁转简、统一大小写、压缩重复字符和空白、变体还原。"""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = _ZERO_WIDTH.sub("", t)
    t = t.translate(_T2S)
    t = "".join(_CIRCLED.get(c, c) for c in t)
    t = re.sub(r"(\D)\1{3,}", r"\1\1\1", t)         # 啊啊啊啊啊 → 啊啊啊（数字不压缩，否则号码会被改坏）
    t = re.sub(r"[ \t　]+", " ", t).strip()
    for pat, rep in VARIANTS:
        t = re.sub(pat, rep, t)
    return t


def squash(text: str) -> str:
    """去掉所有标点空白、小写：用于哈希和长度判断。"""
    return re.sub(r"[\s\W_]+", "", normalize(text)).lower()


def digits_view(text: str) -> str:
    """把中文数字、圈数字、被符号隔开的数字还原成连续数字（用于抽取被拆开的手机号）。"""
    t = "".join(_CN_DIGITS.get(c, c) for c in normalize(text))
    return re.sub(r"(?<=\d)[\s\-_.·,，、*]+(?=\d)", "", t)


URL_RE = re.compile(r"(?:https?://)?((?:[\w-]+\.)+(?:com|cn|net|org|io|top|xyz|cc|me|info|vip|shop|site|club|link|ly))(/[\w./?=&%#-]*)?", re.I)
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
WX_RE = re.compile(r"(?:微信|加微信)\s*(?:号)?\s*[:：]?\s*([A-Za-z][\w-]{5,19})")
QQ_RE = re.compile(r"QQ\s*(?:群|号)?\s*[:：]?\s*(\d{5,11})")
TG_RE = re.compile(r"(?:telegram|@)\s*[:：]?\s*([A-Za-z][\w]{4,31})")


def normalize_url(domain: str, path: str = "") -> str:
    d = domain.lower().strip(".")
    d = d[4:] if d.startswith("www.") else d
    return d + (path or "").rstrip("/").lower()


def extract_entities(text: str) -> dict:
    """风险实体：手机号、证件号、微信、QQ、Telegram、域名/链接。在原文、标准化文本、数字视图上都抽，去重。"""
    views = [text or "", normalize(text), digits_view(text)]
    phones, ids, wx, qq, tg, domains, urls = set(), set(), set(), set(), set(), set(), set()
    for v in views:
        phones.update(PHONE_RE.findall(v))
        ids.update(ID_RE.findall(v))
        wx.update(WX_RE.findall(v))
        qq.update(QQ_RE.findall(v))
        tg.update(x for x in TG_RE.findall(v) if not x.isdigit())
        for m in URL_RE.finditer(v):
            domains.add(normalize_url(m.group(1)))
            urls.add(normalize_url(m.group(1), m.group(2) or ""))
    return {"phone": sorted(phones), "id_card": sorted(ids), "wechat": sorted(wx), "qq": sorted(qq),
            "telegram": sorted(tg), "domain": sorted(domains), "url": sorted(urls)}


QUOTE_RE = re.compile(r"(?:他说|她说|原话是?|引用|转述|有人说)[:：]?\s*[「『“\"]?([^」』”\"\n]{2,100}?)[」』”\"]|"
                      r"[「『“\"]([^」』”\"]{2,200})[」』”\"]")


def quotes(text: str) -> list[str]:
    """引用识别：引号内文字、「他说：」之后的内容。引用他人原话 ≠ 本人发表。"""
    out = []
    for m in QUOTE_RE.finditer(text or ""):
        out.append(m.group(1) or m.group(2))
    return out


# ---------------- 文本指纹与近似重复 ----------------
def content_hash(text: str) -> str:
    s = squash(text)
    return hashlib.sha1(s.encode()).hexdigest()[:16] if s else ""


def _shingles(s: str, k: int = 3) -> list[str]:
    return [s[i:i + k] for i in range(max(1, len(s) - k + 1))] if s else []


def simhash(text: str, bits: int = 64) -> int:
    """SimHash：近似重复检测（改几个字、加几个符号的批量内容汉明距离很小）。"""
    s = squash(text)
    if not s:
        return 0
    v = [0] * bits
    for sh in _shingles(s):
        h = int(hashlib.md5(sh.encode()).hexdigest()[:16], 16)
        for i in range(bits):
            v[i] += 1 if (h >> i) & 1 else -1
    return sum(1 << i for i in range(bits) if v[i] > 0)


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def near_duplicate(a: str, b: str, max_dist: int = 6) -> bool:
    if not squash(a) or not squash(b):
        return False
    if min(len(squash(a)), len(squash(b))) < 8:
        return squash(a) == squash(b)
    return hamming(simhash(a), simhash(b)) <= max_dist


def jaccard(a: str, b: str, k: int = 2) -> float:
    x, y = set(_shingles(squash(a), k)), set(_shingles(squash(b), k))
    return len(x & y) / len(x | y) if x and y else (1.0 if squash(a) and squash(a) == squash(b) else 0.0)

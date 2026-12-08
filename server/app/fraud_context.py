"""Fraud context cues for review. A cue never clears a risk or decides a case."""
import re

from . import textnorm

TOPIC = re.compile(r"诈骗|被骗|防骗|反诈|钓鱼|假客服|骗钱|冒充.{0,8}客服|转账")
CUES = {
    "warning": re.compile(r"反诈|防骗|提醒大家|大家注意|请勿.{0,8}(?:转账|付款|扫描)|切勿.{0,8}(?:转账|付款)|不要.{0,8}(?:转账|付款)"),
    "victim_request": re.compile(r"(?:我|家人|朋友).{0,8}(?:被骗|被诈骗)|被骗.{0,8}(?:怎么办|如何追回|求助|报警)"),
    "attributed_report": re.compile(r"(?:对方|骗子|假客服|客服|警方|新闻|公告).{0,7}(?:声称|说|称|原话|通报|要求)|转述|引用|聊天原话"),
    "payment_instruction": re.compile(r"(?:现在|先|立即|马上|尽快|请|必须|私聊我|联系我).{0,12}(?:转账|付款|汇款|交保证金|交押金)|(?:转账|付款|汇款).{0,8}(?:给我|到我)"),
}

REVIEW_GUIDE = (
    "诈骗语境复核：先用平台原文与上下文定位发言者、引语归属和实际要求转账的一方。"
    "识别反诈提醒、受害者求助、第三方转述或新闻引用。只提到诈骗、金额、联系方式，"
    "或引用他人的诱导话术，均不足以证明被举报人正在实施诈骗。警示语也可能与诱导同现，"
    "请继续核查其本人是否要求付款、冒充身份或把用户引到站外。证据冲突或归属无法验证时提交 uncertain。"
)


def cues(texts):
    """Identify possible context in target content, never in the reporter's claim."""
    normalized = [textnorm.normalize(text) for text in texts if text]
    if not any(TOPIC.search(text) for text in normalized):
        return []
    return [name for name, pattern in CUES.items() if any(pattern.search(text) for text in normalized)]

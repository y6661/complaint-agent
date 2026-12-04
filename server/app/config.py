"""配置：全部从 .env 读取，不在代码里写死任何密钥。"""
import os
from pathlib import Path

from dotenv import load_dotenv

SERVER_DIR = Path(__file__).resolve().parent.parent
load_dotenv(SERVER_DIR / ".env")

DATA_DIR = Path(os.getenv("DATA_DIR") or SERVER_DIR / "data")
KNOWLEDGE_DIR = SERVER_DIR / "knowledge"
ADMIN_DIR = SERVER_DIR / "admin"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "complaint.db"


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


# 模型（OpenAI 兼容接口，默认 DeepSeek）
LLM_BASE_URL = env("LLM_BASE_URL", "https://api.deepseek.com")
LLM_API_KEY = env("LLM_API_KEY") or env("DEEPSEEK_API_KEY")
LLM_MODEL = env("LLM_MODEL", "deepseek-flash")
LLM_THINKING = env("LLM_THINKING", "disabled")

# 服务
HOST = env("HOST", "0.0.0.0")
PORT = int(env("PORT", "8790"))
ADMIN_TOKEN = env("ADMIN_TOKEN")  # 管理员口令（admin 角色），必填
# 其他后台账号：名字:角色:口令，逗号分隔。角色 reviewer 只能审核轻中度处罚和驳回；
# 重处罚、撤回处罚、改规则、改知识库需要 admin
STAFF_TOKENS = env("STAFF_TOKENS")

# 微信小程序。两项都填才会真正调用微信 code2session；不填 = 开发模式（用设备随机 ID 当用户）
WX_APPID = env("WX_APPID")
WX_SECRET = env("WX_SECRET")

# 社区信息（演示用，可改成你自己的论坛）
COMMUNITY_NAME = env("COMMUNITY_NAME", "示例论坛")
SERVICE_CONTACT = env("SERVICE_CONTACT", "客服邮箱 support@example.com（演示）")

# 对话
HISTORY_LIMIT = int(env("HISTORY_LIMIT", "20"))
MAX_STEPS = int(env("MAX_STEPS", "6"))
# 连续几轮没解决（用户说“没用/还是不行”等）就转人工
UNRESOLVED_LIMIT = int(env("UNRESOLVED_LIMIT", "2"))

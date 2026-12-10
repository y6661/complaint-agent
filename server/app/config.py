"""配置：全部从 .env 读取，不在代码里写死任何密钥。"""
import os
from pathlib import Path

from dotenv import load_dotenv

SERVER_DIR = Path(__file__).resolve().parent.parent
load_dotenv(SERVER_DIR / ".env")

# V2.1 P5：演示模式。不需要任何 API Key、不调用大模型（客服和研判都用预设回答）、数据放在单独目录，
# 不碰正式数据；只允许 development / test 环境。
DEMO_MODE = os.getenv("DEMO_MODE", "").strip() == "1"
if DEMO_MODE:
    os.environ.setdefault("APP_ENV", "development")
    # 演示口令固定（数据目录独立），不沿用 .env 里的正式后台口令
    os.environ["ADMIN_TOKEN"] = "demo-admin"
    os.environ["STAFF_TOKENS"] = "xiaowang:reviewer:demo-reviewer"
DATA_DIR = Path(os.getenv("DATA_DIR") or SERVER_DIR / ("data-demo" if DEMO_MODE else "data"))
KNOWLEDGE_DIR = SERVER_DIR / "knowledge"
# V2.1 P7/P8：打包部署（Docker 镜像、Windows 安装包）时程序目录是只读的。第一次启动把自带的社区规则
# 复制到数据目录，之后在后台修改的规则文件都保存在数据目录里（升级程序不会覆盖你改过的规则）。
PACKAGED = os.getenv("CA_PACKAGED", "").strip() == "1"
if PACKAGED:
    _kd = DATA_DIR / "knowledge"
    if not _kd.exists():
        import shutil as _shutil
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _shutil.copytree(KNOWLEDGE_DIR, _kd)
    KNOWLEDGE_DIR = _kd
ADMIN_DIR = SERVER_DIR / "admin"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "complaint.db"

# V2.1 P6：首次启动配置向导写入的本地配置（DATA_DIR/config.local.json）。只补环境变量里没有的项：
# 环境变量 / server/.env 永远优先，所以 Docker、手工部署的做法不受影响。
LOCAL_CONFIG = DATA_DIR / "config.local.json"
LOCAL_KEYS = ("APP_ENV", "ADMIN_TOKEN", "COMMUNITY_NAME", "SERVICE_CONTACT", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
              "WX_APPID", "WX_SECRET", "CORS_ORIGINS", "AGENT_PRIMARY")
LOCAL_TOKEN_PREFIX = "LOOKUP_TOKEN_"  # V2.4：接入引导里填的平台只读接口令牌（只存本机，配置里只写变量名）
# 启动时已经由真实环境变量 / server/.env 决定的项：后台不能改（改了也不生效），接入引导里显示为“由环境变量决定”
ENV_LOCKED = {k for k in (*LOCAL_KEYS, "AGENT_B_SHADOW") if os.environ.get(k, "").strip()}


def local_key_ok(k: str) -> bool:
    import re as _re
    return k in LOCAL_KEYS or bool(_re.match(r"^LOOKUP_TOKEN_[A-Z0-9_]{1,40}$", k))


if LOCAL_CONFIG.exists() and not DEMO_MODE:
    import json as _json
    for _k, _v in (_json.loads(LOCAL_CONFIG.read_text(encoding="utf-8")).get("env") or {}).items():
        if local_key_ok(_k) and isinstance(_v, str) and _v and not os.environ.get(_k, "").strip():
            os.environ[_k] = _v


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


# 模型（OpenAI 兼容接口，默认 DeepSeek）
LLM_BASE_URL = env("LLM_BASE_URL", "https://api.deepseek.com")
LLM_API_KEY = "" if DEMO_MODE else (env("LLM_API_KEY") or env("DEEPSEEK_API_KEY"))  # 演示模式永远不用真实模型
LLM_MODEL = env("LLM_MODEL", "deepseek-flash")
LLM_THINKING = env("LLM_THINKING", "disabled")

# 服务
APP_ENV = env("APP_ENV", "production")
# V2 No.016 环境隔离：development 开发 | test 测试 | staging 预发布 | production 生产。
# staging 与 production 采用同样严格的安全校验；只有 production 允许调用真实论坛的处罚写接口（REAL_EXECUTION）。
# 各环境的数据库（DATA_DIR）、API 凭据和配置必须分开部署，不得共用。
if APP_ENV not in {"development", "test", "staging", "production"}:
    raise RuntimeError("APP_ENV 必须为 development / test / staging / production")


def strict() -> bool:
    """staging / production 都按生产口径做安全校验（读当前 APP_ENV，便于测试切换）。"""
    return APP_ENV in {"staging", "production"}


def real_execution() -> bool:
    """只有 production 能执行真实处置；dev / test / staging 一律不执行真实处罚。"""
    return APP_ENV == "production"
HOST = env("HOST", "127.0.0.1")
PORT = int(env("PORT", "8790"))
ADMIN_TOKEN = env("ADMIN_TOKEN")  # 管理员口令（admin 角色），必填
# 其他后台账号：名字:角色:口令，逗号分隔。角色 reviewer 只能审核轻中度处罚和驳回；
# 重处罚、撤回处罚、改规则、改知识库需要 admin
STAFF_TOKENS = env("STAFF_TOKENS")

# 微信小程序。两项都填才会真正调用微信 code2session；不填 = 开发模式（用设备随机 ID 当用户）
WX_APPID = env("WX_APPID")
WX_SECRET = env("WX_SECRET")
DEV_LOGIN = APP_ENV == "development" and not (WX_APPID or WX_SECRET)
CORS_ORIGINS = [x.strip() for x in env("CORS_ORIGINS").split(",") if x.strip()]
if "*" in CORS_ORIGINS:
    raise RuntimeError("CORS_ORIGINS 必须是明确的来源")


def validate_http_config():
    # V2.1：微信登录变为可选的接入方式。只要求两项要么都填、要么都不填；生产环境不填时终端用户用平台令牌登录。
    # 设备登录（dev）仍然只在显式开发环境、且没有配置微信时可用。
    if DEMO_MODE and APP_ENV not in ("development", "test"):
        raise RuntimeError("演示模式只能在 development / test 环境运行，不能用于预发布或生产")
    if bool(WX_APPID) != bool(WX_SECRET):
        raise RuntimeError("必须同时配置 WX_APPID 和 WX_SECRET，设备登录仅限显式开发环境")
    if strict() and ADMIN_TOKEN and len(ADMIN_TOKEN) < 16:
        raise RuntimeError("生产管理口令至少需要 16 个字符")
    if strict() and STAFF_TOKENS and not ADMIN_TOKEN:
        raise RuntimeError("配置了员工账号但没有管理员口令（ADMIN_TOKEN）")
    # 没有任何管理口令：进入首次配置模式（只有本机能打开 /setup，后台无人能登录），不再直接拒绝启动


def needs_setup() -> bool:
    return not DEMO_MODE and not ADMIN_TOKEN and not STAFF_TOKENS

# 社区信息（演示用，可改成你自己的论坛）
COMMUNITY_NAME = env("COMMUNITY_NAME", "示例论坛")
SERVICE_CONTACT = env("SERVICE_CONTACT", "客服邮箱 support@example.com（演示）")

# 对话
HISTORY_LIMIT = int(env("HISTORY_LIMIT", "20"))
MAX_STEPS = int(env("MAX_STEPS", "6"))
# 连续几轮没解决（用户说“没用/还是不行”等）就转人工
UNRESOLVED_LIMIT = int(env("UNRESOLVED_LIMIT", "2"))

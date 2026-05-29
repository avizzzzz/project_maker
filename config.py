"""
配置管理：从 .env 文件和环境变量读取所有配置。
各节点的模型、温度、最大 Token 等参数统一在此管理。
"""
import os
from pathlib import Path

# 项目根目录
ROOT_DIR = Path(__file__).parent
OUTPUT_DIR = ROOT_DIR / "outputs"
OUTPUT_DIR.mkdir(exist_ok=True)

# 持久化路径
CHAT_HISTORY_FILE = ROOT_DIR / "chat_history.json"
KNOWLEDGE_BASE_DIR = ROOT_DIR / "knowledge_base"
KNOWLEDGE_BASE_DIR.mkdir(exist_ok=True)
PROFILE_DIR = ROOT_DIR / "profile"
PROFILE_DIR.mkdir(exist_ok=True)

# 知识库检索参数
KB_MAX_CHUNKS = 5
KB_CHUNK_SIZE = 2000

# 个人画像参数
PROFILE_MAX_CHARS = 5000  # 画像最大注入字符数（防止挤占 token）
KB_MIN_MATCH_SCORE = 1

# 支持的图片格式
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}

# ============================================================
# 加载 .env
# ============================================================
def _load_env():
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        try:
            raw = env_file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            print(f"[WARN] .env 文件编码异常，正在尝试 GBK 编码...")
            try:
                raw = env_file.read_text(encoding="gbk")
            except Exception:
                print(f"[ERROR] 无法读取 .env 文件，跳过加载")
                return
        for line in raw.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                # 移除行内注释（# 前有空格的视为注释开始）
                comment_idx = line.find(" #")
                if comment_idx > 0:
                    line = line[:comment_idx].strip()
                if "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                # 去除包围引号（单引号或双引号）
                if len(value) >= 2:
                    if (value.startswith('"') and value.endswith('"')) or \
                       (value.startswith("'") and value.endswith("'")):
                        value = value[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = value

_load_env()

# ============================================================
# API 配置
# ============================================================
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

SILICONFLOW_API_KEY = os.environ.get("SILICONFLOW_API_KEY", "")
SILICONFLOW_BASE_URL = os.environ.get("SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1")

DASHSCOPE_API_KEY = os.environ.get("DASHSCOPE_API_KEY", "")

# ============================================================
# 节点模型配置
# ============================================================
# 策略：优先用 DeepSeek（一个账号全搞定），可选配其他供应商
# V3 做轻量级节点（极便宜），V4 做终审（高质量）

NODE_CONFIG = {
    "boundary_explorer": {
        "name": "自适应边界探索官",
        "model": os.environ.get("BOUNDARY_MODEL", "deepseek-v4-flash"),
        "provider": "deepseek",
        "temperature": 0.1,
        "max_tokens": 4096,
        "system_prompt_file": ROOT_DIR / "prompts" / "boundary_explorer.txt",
    },
    "system_architect": {
        "name": "第一性原理架构师",
        "model": os.environ.get("ARCHITECT_MODEL", "deepseek-v4-flash"),
        "provider": "deepseek",
        "temperature": 0.6,
        "max_tokens": 4096,
        "system_prompt_file": ROOT_DIR / "prompts" / "system_architect.txt",
    },
    "red_team_critic": {
        "name": "红队压力测试刺客",
        "model": os.environ.get("CRITIC_MODEL", "deepseek-v4-flash"),
        "provider": "deepseek",
        "temperature": 0.1,
        "max_tokens": 4096,
        "system_prompt_file": ROOT_DIR / "prompts" / "red_team_critic.txt",
    },
    "final_decision": {
        "name": "终审决断综合体",
        "model": os.environ.get("JUDGE_MODEL", "deepseek-v4-pro"),
        "provider": "deepseek",
        "temperature": 0.2,
        "max_tokens": 8192,
        "system_prompt_file": ROOT_DIR / "prompts" / "final_decision.txt",
    },
}

# ============================================================
# 工作流参数
# ============================================================
MAX_RETRIES = 3                # API 调用最大重试次数
RETRY_DELAY = 2                # 重试间隔（秒），指数递增
LLM_TIMEOUT = 120              # LLM API 调用超时（秒）
MAX_CONVERSATION_TURNS = 50    # 单次会话最大对话轮数
MAX_CONSECUTIVE_ERRORS = 3     # 连续错误次数阈值，超过后暂停
OUTPUT_FORMAT = "markdown"     # 输出格式
SAVE_OUTPUT = True             # 是否自动保存输出到文件

# ============================================================
# 获取各 provider 的客户端参数
# ============================================================
def get_client_params(provider: str) -> dict:
    """返回 OpenAI SDK 兼容的客户端参数"""
    if provider == "deepseek":
        return {
            "api_key": DEEPSEEK_API_KEY,
            "base_url": DEEPSEEK_BASE_URL,
        }
    elif provider == "siliconflow":
        return {
            "api_key": SILICONFLOW_API_KEY,
            "base_url": SILICONFLOW_BASE_URL,
        }
    elif provider == "dashscope":
        return {
            "api_key": DASHSCOPE_API_KEY,
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        }
    else:
        raise ValueError(f"Unknown provider: {provider}")


def check_config() -> list[str]:
    """检查配置完整性，返回缺失项列表"""
    issues = []
    if not DEEPSEEK_API_KEY:
        issues.append("DEEPSEEK_API_KEY 未设置（必填）")
    for node_id, cfg in NODE_CONFIG.items():
        prompt_file = cfg["system_prompt_file"]
        if not prompt_file.exists():
            issues.append(f"提示词文件缺失: {prompt_file}")
    return issues

"""NeuroBloom 全局配置。

原则：所有可调参数集中在这里，改配置不改代码。
- 换大模型供应商 = 改 NB_PROVIDER 环境变量（或改 ACTIVE_PROVIDER 一行）
- 换数据库路径 = 改 NB_DB 环境变量
- 冷却时间、置信度阈值等纪律参数也在这里，方便答辩时当场演示"我们是怎么定阈值的"
"""

import os
import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parent


# ---------- 加载 .env ----------
# ★ 为什么必须有这一段：
#   os.getenv() 只会去读环境变量，**不会自己去读 .env 文件**。
#   以前全仓库只有 setup_key.py / setup_llm.py 做了这件事，
#   于是出现一个很容易误判的假象 —— 用向导把 Key 配好了，
#   直接跑 app_loop.py 却报「未配置 API Key」：填了，但没人读。
#   放在这里之后，任何模块 import config 都会自动加载，跑什么入口都不漏。
# 用 setdefault 而不是覆盖：命令行 export 的变量优先级更高；
# 向导重复调用也安全（幂等）。
def _load_dotenv(path: Path) -> int:
    """把 .env 读进环境变量，返回成功读取的条目数。读不到就静默跳过。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0
    n = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):          # 兼容 shell 里那种写法
            key = key[len("export "):].strip()
        if not key:
            continue
        # 只剥最外层成对的引号，不动值里的其它字符（Key 里可能有 - 或 _）
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key not in os.environ:
            os.environ[key] = val
            n += 1
    return n


DOTENV_LOADED = _load_dotenv(ROOT / ".env")

# ---------- 路径 ----------
DB_PATH = Path(os.getenv("NB_DB", str(ROOT / "data" / "neurobloom.db")))
SCHEMA_PATH = ROOT / "schema.sql"
PROMPT_DIR = ROOT / "prompts"            # 场景提示词（B 负责维护，代码只负责加载）
TEMPLATE_PATH = ROOT / "templates" / "fallback.json"  # 降级链第 3 档：模板库

# ---------- 大模型供应商 ----------
# 全部是 OpenAI 兼容接口，所以切换只是换 base_url + model。
# api_key_env：API Key 从环境变量读，绝不写进代码、绝不提交到 git。
PROVIDERS = {
    "intern": {
        "label": "书生·浦语（intern-latest → Intern-S2-Preview-397B）",
        "base_url": "https://chat.intern-ai.org.cn/api/v1",
        "model": "intern-latest",
        "api_key_env": "INTERN_API_KEY",
        "optional_key": False,
    },
    # 下面两个是备用供应商（降级链第 2 档接管时用），不用可以不管
    "qwen": {
        "label": "阿里百炼 qwen-flash",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-flash",
        "api_key_env": "DASHSCOPE_API_KEY",
        "optional_key": False,
    },
    "glm": {
        "label": "智谱 GLM-4.7-Flash",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4.7-flash",
        "api_key_env": "ZHIPU_API_KEY",
        "optional_key": False,
        # ★ 10.15 实测：GLM-4.7 默认开着"思考模式"，而思考消耗的 token 计入输出配额。
        #   同一条问题实测对比：不传参数 → reasoning 607 tokens；关掉 → reasoning 0、总输出 53。
        #   本项目让大模型做的事是"从 8 个预设策略里挑 2–4 个、返回 JSON"，
        #   属极简选择任务，不需要思考链。关掉之后：省约 10 倍 token、延迟更低，
        #   并且避免"配额被思考吃光、正文一个字都没有"这个故障
        #   （MAX_OUTPUT_TOKENS=400 时，思考要 600+，正文必然为空 —— 不是偶发，是必然）。
        "extra_body": {"thinking": {"type": "disabled"}},
        # 备选模型链：主模型过载时按顺序往后试（执行逻辑在 llm_client._try_api）。
        # ★ 10.15 实测：主模型 glm-4.7-flash 高峰期可用率只有 1/4
        #   （上游 1305「该模型当前访问量过大」，等 70 秒也不恢复），
        #   而同一时段 glm-4-flash-250414 是 4/4 —— 两者都免费。
        #   "换模型"是唯一能立刻见效、又不用改上层任何代码的应对。
        "fallback_models": ["glm-4-flash-250414"],
    },
    # 本地网关：指向队友机器上跑的 gateway.py。
    # 凭据由网关持有，本方不需要任何 Key，所以 optional_key = True。
    # 自己一个人开发时留 127.0.0.1 即可；要连队友就把 NB_GATEWAY_URL 换成他的局域网地址。
    "local": {
        "label": "本地网关（团队共用同一个 Key）",
        "base_url": os.getenv("NB_GATEWAY_URL", "http://127.0.0.1:8787/v1"),
        "model": os.getenv("NB_GATEWAY_MODEL", "intern-latest"),
        "api_key_env": "NB_GATEWAY_TOKEN",   # 网关设了口令才需要填
        "optional_key": True,
    },
}
ACTIVE_PROVIDER = os.getenv("NB_PROVIDER", "intern")

# ---------- 调用纪律（对应 ADR-05：触发式调用 + 冷却） ----------
COOLDOWN_SECONDS = 30        # 两次调用之间至少间隔多久
MIN_RATIO_DELTA = 0.20       # α/β 比相对上次触发时的变化幅度，太小不值得打扰用户
CACHE_WINDOW_MINUTES = 10    # 降级第 2 档：多久之内同状态的引导语可以复用
TIMEOUT_SECONDS = 30
MAX_RETRY = 1
MAX_OUTPUT_TOKENS = 400      # 单次生成 30–60 秒可播完的引导语，别写成长文

# ---------- 状态判定（快回路） ----------
# 注意：这里的阈值是演示用的占位桩。
# 真实项目里，状态判定来自项目14 的离线解码结果（band power / CCA），
# 这个模块负责把"原始信号"翻译成"标签 + 置信度 + 趋势"，大模型只接收结构化结果。
BASELINE_INIT_RATIO = 1.50   # 个体基线初始值（α/β 比）
BASELINE_ALPHA = 0.08        # 基线 EMA 更新率：越小越稳，越大越跟手
CONFIDENCE_MIN = 0.55        # 置信度低于此值：不发起干预（宁可不说，也不猜）
STABLE_WINDOW = 5            # 用于计算稳定度的窗口长度

# ---------- 身份标识（两人协作时用来区分是谁在调） ----------
# 网关日志、排错都会用到。默认取机器名，两人机器名不同就自动区分开了。
CLIENT_ID = os.getenv("NB_CLIENT_ID", socket.gethostname() or "unknown")

# ---------- 开发期总开关（两人同时开发时最省心的一件事） ----------
# 平时把 NB_OFFLINE 设为 1：所有调用走降级链（缓存/模板/本地规则），
# 只在需要验证时才真正打 API。这样既不会误耗免费额度，也不会两人撞限流。
FORCE_OFFLINE = os.getenv("NB_OFFLINE", "").strip().lower() in {"1", "true", "yes"}

# ---------- 本地网关（gateway.py，两人共用一个 Key 时用） ----------
# 用法：一人持 Key 起网关，另一人把供应商切成 local 指过来。
# 好处：Key 不离开持有者机器、上游调用统一排队不撞 429、日志集中一处。
GATEWAY_HOST = os.getenv("NB_GATEWAY_HOST", "127.0.0.1")   # 要与队友共用时改成 0.0.0.0 或你的局域网 IP
GATEWAY_PORT = int(os.getenv("NB_GATEWAY_PORT", "8787"))
GATEWAY_UPSTREAM = os.getenv("NB_GATEWAY_UPSTREAM", "intern")   # 网关背后真正调谁
GATEWAY_MAX_RPM = int(os.getenv("NB_GATEWAY_MAX_RPM", "8"))     # 上游限 10 RPM，留 2 次余量给人手动调用
GATEWAY_MAX_WAIT = float(os.getenv("NB_GATEWAY_MAX_WAIT", "60"))  # 排队等待上限，超时返回 429
GATEWAY_TOKEN = os.getenv("NB_GATEWAY_TOKEN", "")   # 留空则不校验口令（仅限可信局域网）
GATEWAY_LOG = ROOT / "data" / "gateway_calls.jsonl"

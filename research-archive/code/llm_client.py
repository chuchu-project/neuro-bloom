"""大模型客户端：供应商抽象 + 调用纪律 + 四级降级链。

对应方案里的三条决策（ADR-02 / 04 / 05）：
  1. 只把【结构化状态】交给大模型（标签 + 数值 + 置信度 + 趋势），原始波形永远不出本地
  2. 大模型属于"慢回路"：可以降级，但不承担安全职责
  3. 降级链：API → 缓存复用 → 模板库 → 纯本地规则。任何一档都不允许抛异常打断训练

零第三方依赖：只用标准库（urllib + json），本机不需要 pip 装任何东西。
换供应商 = 改环境变量 NB_PROVIDER 或 config.ACTIVE_PROVIDER 一行。
"""

from __future__ import annotations

import json
import os
import random
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

import config

LEVEL_NAMES = {0: "api", 1: "cache", 2: "template", 3: "local"}

# 哪些上游错误值得"换个模型再试一次"。
# 429/5xx 是上游过载或故障 —— 换个模型可能立刻就好
# （10.15 实测：glm-4.7-flash 高峰期约 1/4 可用，而备选模型同时段 4/4）。
# 401/403 是 Key 的问题，400 是参数的问题：换模型一样错，别浪费时间。
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# 降级链第 4 档：纯本地规则（连模板文件都读不到时的最后一道保险）
LOCAL_RULES = {
    "relax": "跟着呼吸走三轮：吸气四秒，停两秒，呼气六秒。",
    "focus": "把接下来的一件事缩到三十秒能做完，先做这一件。",
    "anxiety": "先不继续任务：把脚踏实地面，呼气拉长到六秒，做三次。",
    "unknown": "信号还不明确，先保持当前姿势，做三次缓慢呼吸。",
}

# 三档降级都不依赖网络，这个声明会随结果一起返回，便于界面显示"当前档位"
GLOBAL_RULES = """
# 全局纪律（优先级高于上面的策略）
1. 你不是医生，不做诊断、不给用药或治疗建议、不承诺疗效。
2. 若使用者提到身体不适，建议线下就医，不在对话中处理。
3. 使用口语化的短句，第二人称，结尾给一个能立刻执行的动作。
4. 不要重复你最近已经说过的说法；若上次引导反应不佳，换一条完全不同的通道。
5. 只输出引导语正文，不要输出标题、编号、解释或 Markdown 标记。
"""


@dataclass
class LLMResult:
    text: str
    level: int                      # 0=API 1=缓存 2=模板 3=纯本地
    provider: str | None = None
    model: str | None = None
    latency_ms: int = 0
    cache_hit: bool = False
    error: str | None = None

    @property
    def level_name(self) -> str:
        return LEVEL_NAMES.get(self.level, "unknown")


# ---------------------------------------------------------------- 提示词

_prompt_cache: dict[str, str] = {}


def load_scene_prompt(scene: str) -> str:
    """加载场景提示词。内容由内容线（B）维护在 prompts/*.md，代码只负责读。"""
    if scene in _prompt_cache:
        return _prompt_cache[scene]
    path = config.PROMPT_DIR / f"{scene}.md"
    if not path.exists():
        path = config.PROMPT_DIR / "relax.md"
    text = path.read_text(encoding="utf-8")
    _prompt_cache[scene] = text
    return text


def build_messages(scene: str, state: dict, history_summary: str = "", reason: str = "") -> list[dict]:
    system = load_scene_prompt(scene) + "\n" + GLOBAL_RULES
    user = (
        "当前使用者的状态（本地判定结果，不是原始波形）：\n"
        f"- 状态标签：{state['label']}\n"
        f"- 置信度：{state['confidence']:.2f}\n"
        f"- α/β 比：{state['ratio']:.2f}（个人基线 {state['baseline']:.2f}，相对偏离 {state['z_dev']:+.2f}）\n"
        f"- 趋势：{state['trend']}\n"
        f"- 本次触发原因：{reason or '状态变化'}\n\n"
        f"最近几次引导与使用者反应：\n{history_summary or '（无历史，这是本次训练的第一条引导）'}\n\n"
        "请生成一条引导语。"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


# ---------------------------------------------------------------- 降级链第 2/3 档

_templates: dict | None = None


def load_templates() -> dict:
    global _templates
    if _templates is None:
        try:
            raw = json.loads(config.TEMPLATE_PATH.read_text(encoding="utf-8"))
            _templates = {k: v for k, v in raw.items() if not k.startswith("_")}
        except Exception:
            _templates = {}
    return _templates


# ---------------------------------------------------------------- 冷却闸门

class CooldownGate:
    """决定"这次要不要调用大模型"。

    两个条件同时满足才触发：
      ① 状态发生了有意义的变化（标签切换，或 α/β 比偏离超过阈值）
      ② 距离上次调用超过了冷却时间
    置信度不足时一律不触发 —— 宁可不说，也不猜。
    """

    def __init__(self, cooldown: int = config.COOLDOWN_SECONDS, min_delta: float = config.MIN_RATIO_DELTA):
        self.cooldown = cooldown
        self.min_delta = min_delta
        self.last_call_at: datetime | None = None
        self.last_label: str | None = None
        self.last_ratio: float | None = None

    def should_trigger(self, now: datetime, label: str, ratio: float, confidence: float) -> tuple[bool, str]:
        if confidence < config.CONFIDENCE_MIN:
            return False, f"置信度不足（{confidence:.2f} < {config.CONFIDENCE_MIN}），不发起干预"
        if self.last_call_at is None:
            return True, "本次训练的第一条引导"
        elapsed = (now - self.last_call_at).total_seconds()
        if elapsed < self.cooldown:
            return False, f"冷却中（还需 {int(self.cooldown - elapsed)} 秒）"
        if label != self.last_label:
            return True, f"状态切换：{self.last_label} → {label}"
        if self.last_ratio is not None and abs(ratio - self.last_ratio) >= self.min_delta:
            return True, f"α/β 比偏离超过阈值（{self.last_ratio:.2f} → {ratio:.2f}）"
        return False, "状态无显著变化，不重复打扰"

    def mark(self, now: datetime, label: str, ratio: float) -> None:
        self.last_call_at = now
        self.last_label = label
        self.last_ratio = ratio


# ---------------------------------------------------------------- 客户端

class LLMClient:
    """对外只有一个方法：generate()。它永远返回文本，不会抛异常。"""

    def __init__(
        self,
        provider: str | None = None,
        offline: bool = False,
        cache_lookup: Optional[Callable[[str, int], Optional[str]]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ):
        self.provider_name = provider or config.ACTIVE_PROVIDER
        self.offline = offline or config.FORCE_OFFLINE   # NB_OFFLINE=1 时全局强制离线
        self.cache_lookup = cache_lookup          # 由上层注入，避免这里依赖数据库
        self.on_error = on_error or (lambda msg: None)

    # ---- 供应商信息
    @property
    def provider(self) -> dict:
        return config.PROVIDERS[self.provider_name]

    def api_key(self) -> str:
        return os.getenv(self.provider["api_key_env"], "").strip()

    def available(self) -> bool:
        if self.offline:
            return False
        # 本地网关这类上游不需要本方持有凭据（Key 在网关那一侧）
        if self.provider.get("optional_key"):
            return True
        return bool(self.api_key())

    # ---- 模型级降级（10.15 新增）
    def model_chain(self) -> list[str]:
        """本次调用会依次尝试的模型：主模型在前，备选在后。

        ★ 为什么需要这一层：免费档的 1305（"该模型当前访问量过大"）是
          **上游过载**，不是我们的配额用完。等是等不回来的（实测等 70 秒仍不通），
          换模型才是唯一立刻见效的办法 —— 而且完全不用改上层代码，
          generate() / complete() 的调用方一行都不用动。
        """
        p = self.provider
        chain = [p["model"]]
        for m in (p.get("fallback_models") or []):
            if m and m not in chain:
                chain.append(m)
        return chain

    def _try_api(self, messages: list[dict]) -> tuple[str, str | None, str | None]:
        """沿模型链依次尝试，返回 (文本, 命中的模型, 最后的错误)。

        文本为空字符串 = 整条链都失败，调用方据此继续走降级链的下一档。
        **本方法不抛异常**：所有异常都在这里被翻译成错误字符串。
        """
        error: str | None = None
        for idx, model in enumerate(self.model_chain()):
            if idx > 0:
                # 把"换模型了"这件事记下来。答辩时要能拿出降级轨迹，
                # 而不是只说一句"它能容错" —— 轨迹是可验证的证据。
                self.on_error(f"主模型不可用，改试备选 {model}（上一模型：{error}）")
            stop_all = False
            for attempt in range(config.MAX_RETRY + 1):
                try:
                    text = self._request(messages, model=model)
                    if text:
                        return text, model, None
                    error = "接口返回空内容"
                except urllib.error.HTTPError as exc:
                    error = f"HTTP {exc.code}（{exc.reason}）"
                    if exc.code in (401, 403):
                        # Key 的问题：换模型也一样，直接放弃整条链
                        stop_all = True
                        break
                    if exc.code not in RETRYABLE_STATUS:
                        # 参数类错误：只跳过当前模型。链上下一个仍值得一试，
                        # 因为不同模型对同一个参数的容忍度确实不一样。
                        break
                except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
                    error = f"网络不可达或超时（{exc}）"
                    if attempt >= config.MAX_RETRY:
                        # 同一个域名，网络问题换模型也解决不了
                        stop_all = True
                except Exception as exc:                      # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
                if attempt < config.MAX_RETRY:
                    time.sleep(0.8)
            if stop_all:
                break
        return "", None, error

    # ---- 真正的网络调用（流式）
    def _request(self, messages: list[dict], model: str | None = None) -> str:
        p = self.provider
        url = p["base_url"].rstrip("/") + "/chat/completions"
        payload = {
            "model": model or p["model"],
            "messages": messages,
            "stream": True,
            "temperature": 0.85,
            "max_tokens": config.MAX_OUTPUT_TOKENS,
        }
        # 供应商特定的附加字段（例：智谱用 thinking={"type":"disabled"} 关掉思考模式）。
        # 写成配置项而不是写死在这里，是为了不给不认识的供应商塞它不认的参数
        # —— 那会直接换来一个 400，而不是优雅降级。
        payload.update(p.get("extra_body") or {})
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            # 网关靠这个头区分是谁在调，方便排查"是不是两个人撞在一起了"
            "X-Client": config.CLIENT_ID,
        }
        key = self.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        pieces: list[str] = []
        with urllib.request.urlopen(req, timeout=config.TIMEOUT_SECONDS) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                except json.JSONDecodeError:
                    continue
                choices = obj.get("choices") or [{}]
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    pieces.append(piece)
        return "".join(pieces).strip()

    # ---- 对外唯一入口
    def generate(self, scene: str, state: dict, history_summary: str = "", reason: str = "") -> LLMResult:
        messages = build_messages(scene, state, history_summary, reason)
        error: str | None = None

        # 第 1 档：调用 API（主模型不行就换备选模型，见 model_chain）
        if self.available():
            started = time.time()
            text, used_model, error = self._try_api(messages)
            if text:
                return LLMResult(
                    text=text,
                    level=0,
                    provider=self.provider_name,
                    model=used_model,
                    latency_ms=int((time.time() - started) * 1000),
                )
        else:
            error = "离线模式或未配置 API Key"

        if error:
            self.on_error(error)

        # 第 2 档：缓存复用（同状态、同一次训练窗口内的上一条引导语）
        if self.cache_lookup:
            cached = self.cache_lookup(state["label"], config.CACHE_WINDOW_MINUTES)
            if cached:
                return LLMResult(text=cached, level=1, cache_hit=True, error=error)

        # 第 3 档：模板库
        templates = load_templates().get(state["label"]) or load_templates().get("unknown") or []
        if templates:
            return LLMResult(text=random.choice(templates), level=2, error=error)

        # 第 4 档：纯本地规则
        return LLMResult(text=LOCAL_RULES.get(state["label"], LOCAL_RULES["unknown"]), level=3, error=error)

    # ---- 通用入口：给"多日趋势 → 自然语言周报"这类非引导场景用
    def complete(self, messages: list[dict], fallback_text: str) -> LLMResult:
        """失败时返回 fallback_text，永不抛异常、永不返回空。"""
        if self.available():
            started = time.time()
            text, used_model, error = self._try_api(messages)
            if text:
                return LLMResult(
                    text=text,
                    level=0,
                    provider=self.provider_name,
                    model=used_model,
                    latency_ms=int((time.time() - started) * 1000),
                )
            self.on_error(error or "接口返回空内容")
        else:
            self.on_error("离线模式或未配置 API Key")
        return LLMResult(text=fallback_text, level=2)

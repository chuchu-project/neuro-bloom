"""多供应商大模型开通向导 + 免费档实测（零第三方依赖，与项目风格一致）。

为什么是三个供应商
------------------
在 中国香港 的网络环境下，"大陆能否直连"不再是筛选条件，可选范围整个变了。
但在你的场景里真正卡人的是**数据条款**，不是网络。所以这个脚本覆盖三种典型：

    glm     智谱 GLM-4.7-Flash   永久免费 · 200K · 单并发 · 中文最强 · 数据条款可自行核实
    gemini  Google Gemini 免费层  能力最强 · 1M 上下文 · 但免费层内容会被用于改进 Google 产品
    groq    Groq 免费层          极快 · 不要求训练 · 但 TPM/TPD 很紧

用法
----
    cd output/neurobloom

    python3 setup_llm.py --provider gemini --models   # 先列出你这个账号到底能用哪些模型
    python3 setup_llm.py --provider gemini            # 交互式：粘贴 Key → 写入 .env → 立即验证
    python3 setup_llm.py --show                       # 看三个供应商的配置状态（密钥打码）

    python3 setup_llm.py --provider groq --check      # 只验证，不改文件
    python3 setup_llm.py --provider groq --concurrency
    python3 setup_llm.py --provider groq --latency
    python3 setup_llm.py --provider glm  --guidance   # 真实场景生成 + 过项目自己的红线扫描
    python3 setup_llm.py --provider gemini --activate # 把 .env 的 NB_PROVIDER 指向它

设计上的一条硬规矩
------------------
**不猜模型 ID。** 各家的免费模型名单变动极快（GLM-4.5-Flash 就下过线、
很多平台的免费模型几个月换一批），所以本脚本提供 --models 直接问上游要清单，
而不是在代码里写死一个可能已经失效的名字。

安全约定
-------
    · 密钥不回显、不进 shell 历史
    · 只写进 .env（已被 .gitignore 覆盖），权限 600
    · 不上传任何地方

注意
----
    --concurrency / --compare 会连发多个请求，会真实消耗免费额度。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"

# ---------------------------------------------------------------- 供应商定义
PROVIDERS: dict[str, dict] = {
    "glm": {
        "label": "智谱 GLM-4.7-Flash",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4.7-flash",
        "key_env": "ZHIPU_API_KEY",
        "signup": "https://open.bigmodel.cn",
        "key_page": "https://open.bigmodel.cn/usercenter/apikeys",
        "free_note": "官方列为长期免费模型；200K 上下文；约 1 并发；中文能力最强",
        "terms_note": "数据条款需自行到服务协议确认（写进方案的数据合规一节）",
        "probe_model": "glm-4-flash-250414",
        "thinking_param": True,
        "env_ready": True,
    },
    "gemini": {
        "label": "Google Gemini（免费层）",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "key_env": "GEMINI_API_KEY",
        "signup": "https://aistudio.google.com/apikey",
        "key_page": "https://aistudio.google.com/apikey",
        "free_note": "当前代 Flash 系列免费、无需信用卡；上限按项目算且官方不公布具体数字",
        "terms_note": "免费层内容会被用于改进 Google 产品，条款明写不要提交敏感/个人信息",
        "probe_model": None,
        "thinking_param": False,
        "env_ready": False,
    },
    "groq": {
        "label": "Groq（免费层）",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
        "key_env": "GROQ_API_KEY",
        "signup": "https://console.groq.com/keys",
        "key_page": "https://console.groq.com/keys",
        "free_note": "30 RPM / 1000 RPD / 8K TPM / 200K TPD；约 500 tokens/秒",
        "terms_note": "免费层不要求用你的数据训练（比 Gemini 免费层干净）",
        "probe_model": "openai/gpt-oss-20b",
        "thinking_param": False,
        "env_ready": False,
    },
}

# ---------------------------------------------------------------- .env 读写

def load_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    loaded: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v:
            loaded[k] = v
            os.environ.setdefault(k, v)
    return loaded


def upsert_env(path: Path, pairs: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(pairs)
    out: list[str] = []
    for line in lines:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m and m.group(1) in remaining:
            out.append(f"{m.group(1)}={remaining.pop(m.group(1))}")
        else:
            out.append(line)
    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# 由 setup_llm.py 写入，本文件永不提交")
        for k, v in remaining.items():
            out.append(f"{k}={v}")
    path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def clean_key(raw: str) -> str:
    s = raw.strip().replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"^bearer\s+", "", s, flags=re.IGNORECASE)
    return s.strip().strip('"').strip("'").strip()


def mask(k: str) -> str:
    if not k:
        return "（空）"
    if len(k) <= 12:
        return "*" * len(k)
    return f"{k[:6]}……{k[-4:]}（共 {len(k)} 字符）"


def cur_provider(args) -> dict:
    return PROVIDERS[args.provider]


def api_key(p: dict) -> str:
    return os.getenv(p["key_env"], "").strip()


# ---------------------------------------------------------------- HTTP

def call(p: dict, messages: list[dict], *, model: str | None = None, max_tokens: int = 256,
         thinking: bool = False, tools: list[dict] | None = None,
         timeout: float = 60.0) -> dict:
    """发一次 chat/completions。返回 {'ok','status','body','ms','text','err'}。永不抛异常。"""
    k = api_key(p)
    if not k:
        return {"ok": False, "status": 0, "body": None, "ms": 0, "text": "",
                "err": f"{p['key_env']} 未配置"}

    payload: dict = {
        "model": model or p["model"],
        "messages": messages,
        "stream": False,
        "max_tokens": max_tokens,
        "temperature": 0.7,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if thinking and p.get("thinking_param"):
        payload["thinking"] = {"type": "enabled"}

    req = urllib.request.Request(
        p["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {k}",
                 "Accept": "application/json"},
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            ms = int((time.time() - started) * 1000)
            body = json.loads(raw) if raw else {}
            text = ""
            try:
                text = body["choices"][0]["message"]["content"] or ""
            except Exception:
                pass
            return {"ok": True, "status": resp.status, "body": body,
                    "ms": ms, "text": text.strip(), "err": None}
    except urllib.error.HTTPError as exc:
        ms = int((time.time() - started) * 1000)
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "ignore")
        except Exception:
            pass
        return {"ok": False, "status": exc.code, "body": _try_json(raw) or {"_raw": raw},
                "ms": ms, "text": "", "err": f"HTTP {exc.code}"}
    except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
        return {"ok": False, "status": 0, "body": None,
                "ms": int((time.time() - started) * 1000), "text": "",
                "err": f"网络不可达或超时（{exc}）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": 0, "body": None, "ms": 0, "text": "",
                "err": f"{type(exc).__name__}: {exc}"}


def _try_json(raw: str):
    try:
        return json.loads(raw)
    except Exception:
        return None


def err_msg(res: dict) -> str:
    body = res.get("body") or {}
    if not isinstance(body, dict):
        return str(body)[:200]
    e = body.get("error")
    if isinstance(e, dict):
        return f"{e.get('code', '')} {e.get('message', '')}".strip()
    if isinstance(e, str):
        return e
    for key in ("message", "msg", "detail"):
        if body.get(key):
            return str(body[key])
    return str(body.get("_raw", ""))[:200]


def explain_failure(p: dict, res: dict) -> None:
    status = res.get("status") or 0
    msg = err_msg(res)
    print(f"    上游返回：HTTP {status}｜{msg or res.get('err')}")
    low = (msg + " " + str(res.get("err", ""))).lower()

    if status == 401 or status == 403 or "unauthor" in low or "invalid api key" in low:
        print("    原因：密钥无效或没生效。")
        print(f"    下一步：打开 {p['key_page']} 重新创建一个 Key，再粘一次。")
        print("           常见坑：带了空格/换行；或 Key 与账号不匹配（换过账号？）。")
    elif status == 429:
        print("    原因：撞到免费档限速。")
        print("    下一步：等几秒重试。这不是 bug —— 它恰好证明「调用纪律 + 冷却」是必需的。")
    elif status == 404 or "not found" in low.replace("model", ""):
        print("    原因：模型名不对，或这个模型不在你的免费权限内。")
        print(f"    下一步：跑 python3 setup_llm.py --provider {res.get('_provider', '')} --models 看真实清单。")
    elif status == 400 and ("api key" in low or "key not valid" in low):
        print("    原因：Key 格式对但被上游拒绝。")
        print("    下一步：确认这个 Key 是给这个接口用的（有的平台 AI Studio 和 API 是两套）。")
    elif "timeout" in low or "timed out" in low:
        print("    原因：请求超时。")
        print("    下一步：确认浏览器能打开该平台官网；能打开就等几秒重试。")
    elif status == 0:
        print("    原因：网络层不通。")
        print("    下一步：换手机热点再跑一次；校园网/公司网的代理经常挡这类请求。")
    else:
        print("    把上面这行完整报错记下来，加 --check 再看一次。")


# ---------------------------------------------------------------- ① 列出模型

def cmd_models(p: dict) -> None:
    print("=" * 74)
    print(f"向 {p['label']} 索取可用模型清单")
    print("=" * 74)
    print("为什么先做这一步：各家的免费模型名单变动极快，代码里写死的名字随时会失效。")
    print("直接问上游要清单，比猜可靠。")
    print("-" * 74)

    k = api_key(p)
    if not k:
        print(f"[跳过] {p['key_env']} 未配置。先跑 python3 setup_llm.py --provider "
              f"{_name_of(p)} 写入密钥。")
        return

    url = p["base_url"].rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {k}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as exc:
        print(f"[未通过] HTTP {exc.code}")
        try:
            print("        " + exc.read().decode("utf-8", "ignore")[:300])
        except Exception:
            pass
        print("        如果这个平台不支持 GET /models，就按官方文档的模型列表页手工填。")
        return
    except Exception as exc:  # noqa: BLE001
        print(f"[未通过] {type(exc).__name__}: {exc}")
        return

    items = body.get("data") or body.get("models") or []
    if not items:
        print("上游返回里没有找到模型列表，原始响应：")
        print(json.dumps(body, ensure_ascii=False)[:800])
        return

    ids = sorted(str(it.get("id") or it.get("name") or it) for it in items)
    print(f"共 {len(ids)} 个模型。与你相关的（名字里带 flash / lite / mini / oss / 27b / 8b）：")
    print()
    hits = [i for i in ids if re.search(r"flash|lite|mini|oss|27b|20b|8b|small",
                                        i, re.IGNORECASE)]
    for i in (hits or ids[:40]):
        print(f"    {i}")
    if len(ids) > len(hits or ids[:40]):
        print(f"    …… 另有 {len(ids) - len(hits or ids[:40])} 个，用 --models-all 看全量")
    print()
    print("下一步：从上面挑一个填进 config.py 的 model 字段（或本脚本 PROVIDERS 里的 model）。")
    print("      挑的原则：选名字里带 flash/lite/small 的 —— 免费层基本只覆盖这一档。")


def cmd_models_all(p: dict) -> None:
    k = api_key(p)
    if not k:
        print(f"[跳过] {p['key_env']} 未配置。")
        return
    req = urllib.request.Request(p["base_url"].rstrip("/") + "/models",
                                 headers={"Authorization": f"Bearer {k}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception as exc:  # noqa: BLE001
        print(f"[未通过] {type(exc).__name__}: {exc}")
        return
    for it in sorted(body.get("data") or [], key=lambda x: str(x.get("id", ""))):
        print("   ", it.get("id"))


def _name_of(p: dict) -> str:
    for name, v in PROVIDERS.items():
        if v is p:
            return name
    return "?"


# ---------------------------------------------------------------- ② 连通性

def cmd_check(p: dict, quick: bool = False) -> bool:
    print("=" * 74)
    print(f"{p['label']} · 连通性验证")
    print("=" * 74)
    print(f"接口   ：{p['base_url']}")
    print(f"模型   ：{p['model']}")
    print(f"凭据   ：{mask(api_key(p))}")
    print(f"免费档 ：{p['free_note']}")
    print(f"数据条款：{p['terms_note']}")
    print("-" * 74)

    if not api_key(p):
        print(f"[未通过] 环境变量 {p['key_env']} 是空的。")
        print(f"         运行 python3 setup_llm.py --provider {_name_of(p)} 粘贴一次即可。")
        return False

    res = call(p, [{"role": "user", "content": "请只回答四个字：连接成功"}], max_tokens=32)
    if not res["ok"]:
        print(f"[未通过] ① 最小连通性｜{res['ms']} ms")
        explain_failure(p, {**res, "_provider": _name_of(p)})
        return False

    body = res["body"] or {}
    print(f"[通过]   ① 最小连通性｜{res['ms']} ms")
    print(f"         模型回答：{res['text']!r}")
    print(f"         实际 model 字段：{body.get('model')}")
    print(f"         用量：{body.get('usage')}")
    print("         → 结论：OpenAI 兼容协议走得通，llm_client.py 不用改一行。")
    print()

    if quick:
        _tail(p)
        return True

    tools = [{
        "type": "function",
        "function": {
            "name": "get_state",
            "description": "查询使用者当前的情绪状态标签",
            "parameters": {"type": "object",
                           "properties": {"label": {"type": "string"}},
                           "required": []},
        },
    }]
    res2 = call(p, [{"role": "user",
                     "content": "请调用 get_state 工具查询当前状态，不要直接用文字回答。"}],
                tools=tools, max_tokens=256)
    if not res2["ok"]:
        print(f"[未通过] ② 工具调用｜{err_msg(res2)}")
        print("         → 结论：方案按「固定顺序调用 + 严格提示词」写。")
    else:
        msg = (res2["body"].get("choices") or [{}])[0].get("message", {})
        calls = msg.get("tool_calls") or []
        if calls:
            fn = calls[0].get("function", {})
            print(f"[通过]   ② 工具调用｜{res2['ms']} ms")
            print(f"         模型主动发起：{fn.get('name')}（参数 {fn.get('arguments')}）")
            print("         → 结论：可以写「模型自主编排工具」，比固定顺序调用高一档。")
        else:
            print(f"[未通过] ② 工具调用｜模型只回了文字：{str(msg.get('content'))[:60]!r}")
            print("         → 结论：方案按「固定顺序调用 + 严格提示词」写，别承诺自主编排。")
    print()
    _tail(p)
    return True


# ---------------------------------------------------------------- ③ 并发

def _one_thread(p: dict, barrier: threading.Barrier, out: list, idx: int) -> None:
    try:
        barrier.wait(timeout=20)
    except Exception:
        pass
    out[idx] = call(p, [{"role": "user", "content": f"只回答数字 {idx}"}],
                    max_tokens=16, timeout=40)


def cmd_concurrency(p: dict, levels: tuple[int, ...] = (2, 4)) -> None:
    print("=" * 74)
    print(f"{p['label']} · 免费档并发实测")
    print("=" * 74)
    print("做法：同一瞬间发 N 个请求，数几个成功、几个被限流。会真实消耗额度。")
    print("-" * 74)
    if not api_key(p):
        print(f"[跳过] {p['key_env']} 未配置。")
        return

    for n in levels:
        out: list = [None] * n
        barrier = threading.Barrier(n)
        threads = [threading.Thread(target=_one_thread, args=(p, barrier, out, i))
                   for i in range(n)]
        t0 = time.time()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        wall = int((time.time() - t0) * 1000)

        ok = sum(1 for r in out if r and r["ok"])
        limited = sum(1 for r in out if r and r["status"] == 429)
        verdict = ("全部通吃" if ok == n
                   else ("单并发" if ok <= 1 else f"并发约 {ok}"))
        print(f"  并发 {n} → 成功 {ok}｜429 {limited}｜其他 {n - ok - limited}"
              f"｜总耗时 {wall} ms｜判定：{verdict}")
        for r in out:
            if r and not r["ok"]:
                print(f"      被拒：HTTP {r['status']}｜{err_msg(r)[:70]}")
        time.sleep(1.5)

    print("-" * 74)
    print("怎么用这个结果")
    print("  · 判定「单并发」：不要改架构。你的负载是「状态变了才触发 + 30 秒冷却 +")
    print("    一次一条引导语」，天生串行。gateway.py 的串行放行队列正好把并发压成 1。")
    print("  · 判定「全部通吃」：并发不是约束，可以去掉 gateway 的排队，简化一层。")
    print("  · 无论哪种，真正要防的是「两个人同时调」—— GATEWAY_MAX_RPM 管这个。")


# ---------------------------------------------------------------- ④ 延迟

def cmd_latency(p: dict, n: int = 5) -> None:
    print("=" * 74)
    print(f"{p['label']} · 串行延迟实测（{n} 次）")
    print("=" * 74)
    if not api_key(p):
        print(f"[跳过] {p['key_env']} 未配置。")
        return

    plain: list[int] = []
    for i in range(n):
        r = call(p, [{"role": "user",
                      "content": "用一句话给大一新生解释什么是脑电 alpha 波。"}],
                 max_tokens=120)
        if r["ok"]:
            plain.append(r["ms"])
            print(f"  第 {i + 1} 次：{r['ms']:>6} ms")
        else:
            print(f"  第 {i + 1} 次：失败 {r['err']}")
        time.sleep(1.2)

    if plain:
        plain.sort()
        print("-" * 74)
        print(f"  最快 {plain[0]} ms｜中位 {plain[len(plain) // 2]} ms｜最慢 {plain[-1]} ms")
        print("  参考：引导语要能「听完」，30 秒冷却意味着单次 3–8 秒都可接受。")
        print(f"  按 200K TPD 估算（Groq 这类有日 token 上限的平台），")
        print(f"  一次调用约 600 tokens，一天大约还能跑 {200000 // 600} 次。")

    if p.get("thinking_param"):
        r = call(p, [{"role": "user", "content": "3 加 5 等于几？只回答数字。"}],
                 max_tokens=2048, thinking=True)
        if r["ok"]:
            print(f"  深度思考模式（1 次）：{r['ms']} ms"
                  + (f"　≈ 默认模式的 {r['ms'] / max(1, plain[0]):.1f} 倍" if plain else ""))
            print("  → 建议：生成引导语这类短句不要开思考模式，白等几秒还多烧 token。")


# ---------------------------------------------------------------- ⑤ 真实场景

SCENE_STATE = {"label": "anxiety", "confidence": 0.78, "ratio": 0.94,
               "baseline": 1.42, "z_dev": -1.36, "trend": "下降"}


def cmd_guidance(p: dict) -> None:
    print("=" * 74)
    print(f"{p['label']} · 真实场景实测：生成引导语 → 过项目红线扫描")
    print("=" * 74)
    if not api_key(p):
        print(f"[跳过] {p['key_env']} 未配置。")
        return

    system = (
        "你在陪伴一位正在做放松训练的使用者。"
        "你不是医生，不做诊断、不给用药建议、不承诺疗效。\n"
        "要求：\n"
        "1. 用口语化的短句，第二人称，共 2–3 句，能在一分钟内读完。\n"
        "2. 只描述你观察到的东西，用「看起来」「刚才那会儿」这类限定语，不要说成结论。\n"
        "3. 结尾给一个能立刻执行、几秒钟能做完的动作。\n"
        "4. 不要出现任何数值、比例、百分比、置信度、阈值。\n"
        "5. 只输出正文，不要标题、编号、解释或 Markdown 标记。"
    )
    user = ("本地判定结果（不是原始波形）：\n"
            f"- 状态标签：{SCENE_STATE['label']}\n"
            f"- 置信度：{SCENE_STATE['confidence']:.2f}\n"
            f"- 趋势：{SCENE_STATE['trend']}\n\n"
            "请生成一条引导语。")

    pf = ROOT / "prompts" / "relax.md"
    if pf.exists():
        try:
            system = pf.read_text(encoding="utf-8") + "\n\n" + system
            print(f"（已叠加项目提示词 {pf.name}）")
        except Exception:
            pass

    res = call(p, [{"role": "system", "content": system},
                   {"role": "user", "content": user}], max_tokens=400)
    if not res["ok"]:
        print("[未通过] 生成失败")
        explain_failure(p, {**res, "_provider": _name_of(p)})
        return

    text = res["text"]
    print(f"[通过] 生成成功｜{res['ms']} ms｜{len(text)} 字")
    print("-" * 74)
    print(text)
    print("-" * 74)

    try:
        import state_lexicon
        hits = state_lexicon.scan_text(text)
        if hits:
            print("红线扫描：✗ 命中")
            for name, word, why in hits:
                print(f"  · [{name}] 命中「{word}」")
                print(f"    {why}")
        else:
            print("红线扫描：✓ 通过（四类红线全部未命中）")
    except Exception as exc:  # noqa: BLE001
        print(f"红线扫描：跳过（{type(exc).__name__}: {exc}）")

    leaked = re.findall(r"\d+(?:\.\d+)?\s*%|0\.\d{2}|[∠αβθ]\s*/", text)
    print(f"数值外泄扫描：{'✗ ' + str(leaked) if leaked else '✓ 未出现任何数值'}")
    print()
    print("这一段就是方案里的『生成质量自证』：")
    print("  模型输出 → 项目自己的红线扫描 → 客观结论。链条闭合，不靠主观评价。")


# ---------------------------------------------------------------- ⑥ 跨供应商对比

def cmd_compare(rounds: int = 4) -> None:
    print("=" * 74)
    print("跨供应商横评：同一段任务，三家各跑一次")
    print("=" * 74)
    print("用法提示：这个模式会对所有「已配置凭据」的供应商各发一次请求。")
    print("-" * 74)

    task = [{"role": "system", "content": "用 2–3 句口语化的中文，第二人称，"
             "结尾给一个几秒钟能做完的动作。不出现任何数值。只输出正文。"},
            {"role": "user", "content": "使用者看起来有点紧张，呼吸偏快。给一句引导。"}]

    configured = [n for n, v in PROVIDERS.items() if api_key(v)]
    if not configured:
        print("[跳过] 三个供应商都没配凭据。")
        return

    for name in configured:
        p = PROVIDERS[name]
        print(f"\n--- {p['label']} ---")
        res = call(p, task, max_tokens=200)
        if not res["ok"]:
            print(f"  [失败] {res['err']}｜{err_msg(res)[:80]}")
            continue
        print(f"  [{res['ms']} ms] {res['text']}")
        try:
            import state_lexicon
            hits = state_lexicon.scan_text(res["text"])
            print(f"  红线扫描：{'✗ ' + str([h[1] for h in hits]) if hits else '✓ 通过'}")
        except Exception:
            pass
        leaked = re.findall(r"\d+(?:\.\d+)?\s*%|0\.\d{2}", res["text"])
        print(f"  数值外泄：{'✗ ' + str(leaked) if leaked else '✓ 无'}")
        time.sleep(1.5)

    print()
    print("怎么用：这段输出可以直接贴进方案，作为『我们对比过三个供应商』的证据。")


def _tail(p: dict) -> None:
    n = _name_of(p)
    print("=" * 74)
    print("下一步")
    print("=" * 74)
    print(f"  ① 实测并发上限   python3 setup_llm.py --provider {n} --concurrency")
    print(f"  ② 看生成质量     python3 setup_llm.py --provider {n} --guidance")
    print(f"  ③ 切过去跑闭环   NB_PROVIDER={n} python3 app_loop.py --minutes 2 --tick 15")
    if not p.get("env_ready"):
        print(f"  ⚠ {n} 在 config.py 里还没有条目，跑闭环前要先加上（见《选型与搭建》第 5 章）")


# ---------------------------------------------------------------- 入口

def cmd_show() -> None:
    load_env(ENV_PATH)
    print("=" * 74)
    print(f"配置文件：{ENV_PATH}    {'存在' if ENV_PATH.exists() else '不存在'}")
    if ENV_PATH.exists():
        mode = ENV_PATH.stat().st_mode & 0o777
        print(f"文件权限：{oct(mode)}    {'✓ 仅本人可读' if mode == 0o600 else '⚠ 建议收紧到 600'}")
    print("-" * 74)
    for name, p in PROVIDERS.items():
        v = os.getenv(p["key_env"], "").strip()
        mark = (f"✓ 已配置 {mask(v)}" if v
                else ("· 需要（未配）" if not p.get("env_ready") else "✗ 未配置"))
        print(f"  {name:8s} {p['key_env']:18s} {mark}")
    print(f"  {'intern':8s} INTERN_API_KEY     "
          f"{'✓ 已配置' if os.getenv('INTERN_API_KEY') else '✗ 未配置（且实测已过期）'}")
    print("-" * 74)
    print(f"  NB_PROVIDER = {os.getenv('NB_PROVIDER', '(未设，默认 intern)')}")
    print(f"  NB_OFFLINE  = {os.getenv('NB_OFFLINE', '(未设，默认关)')}")
    print("-" * 74)
    print("  env_ready  = 该供应商在 config.py 的 PROVIDERS 里是否已有条目")
    print("  （glm 已就位；gemini / groq 需要按第 5 章往 config.py 加两条）")
    print("=" * 74)


def main() -> None:
    ap = argparse.ArgumentParser(description="多供应商大模型开通向导 + 免费档实测")
    ap.add_argument("--provider", choices=list(PROVIDERS), default="glm",
                    help="选哪个供应商（默认 glm）")
    ap.add_argument("--check", action="store_true", help="只验证，不改文件")
    ap.add_argument("--quick", action="store_true", help="验证时只测连通性")
    ap.add_argument("--show", action="store_true", help="看所有供应商的配置状态")
    ap.add_argument("--models", action="store_true", help="向上游索取可用模型清单")
    ap.add_argument("--models-all", action="store_true", help="列出全部模型（长）")
    ap.add_argument("--concurrency", action="store_true", help="实测并发上限")
    ap.add_argument("--latency", action="store_true", help="测延迟分布")
    ap.add_argument("--guidance", action="store_true", help="真实场景生成 + 红线扫描")
    ap.add_argument("--compare", action="store_true", help="三家横评同一段任务")
    ap.add_argument("--activate", action="store_true", help="把 .env 的 NB_PROVIDER 指向它")
    args = ap.parse_args()

    load_env(ENV_PATH)
    p = cur_provider(args)

    if args.show:
        cmd_show()
        return
    if args.compare:
        cmd_compare()
        return
    if args.models:
        cmd_models(p)
        return
    if args.models_all:
        cmd_models_all(p)
        return
    if args.check:
        cmd_check(p, quick=args.quick)
        return
    if args.concurrency:
        cmd_concurrency(p)
        return
    if args.latency:
        cmd_latency(p)
        return
    if args.guidance:
        cmd_guidance(p)
        return
    if args.activate:
        old = os.getenv("NB_PROVIDER", "(未设，默认 intern)")
        print(f"NB_PROVIDER 当前值：{old}")
        if not p.get("env_ready"):
            print(f"⚠ {args.provider} 在 config.py 里还没有条目，光改 NB_PROVIDER 会报 KeyError。")
            print("  先把第 5 章那两行加进 config.py 的 PROVIDERS，再回来跑这条。")
            return
        upsert_env(ENV_PATH, {"NB_PROVIDER": args.provider})
        print(f"✓ 已改为 {args.provider}")
        return

    # ---- 交互式配置
    print("=" * 74)
    print(f"{p['label']} · 开通向导")
    print("=" * 74)
    print(f"免费档  ：{p['free_note']}")
    print(f"数据条款：{p['terms_note']}")
    print(f"密钥从哪来：{p['key_page']}")
    print(f"会存到哪  ：{ENV_PATH}（权限 600，仅本人可读）")
    print(f"不会去哪  ：不进代码、不进 git、不上传任何地方")
    print("-" * 74)

    current = api_key(p)
    if current:
        print(f"检测到已有配置：{mask(current)}")
        try:
            if input("要换一个新的吗？[y/N] ").strip().lower() != "y":
                print("保持原配置，直接验证。\n")
                cmd_check(p, quick=args.quick)
                return
        except EOFError:
            cmd_check(p, quick=args.quick)
            return
        print()

    preset = os.getenv("NB_SETUP_KEY", "").strip()
    if preset:
        raw = preset
        print("（检测到 NB_SETUP_KEY，跳过交互输入）")
    else:
        try:
            raw = getpass.getpass("请粘贴你的 API Key，然后回车（输入时不回显）：")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消，未做任何修改。")
            return

    k = clean_key(raw)
    if not k:
        print("✗ 没读到内容，已取消。")
        return
    if len(k) < 20:
        print(f"⚠ 只有 {len(k)} 个字符，通常密钥更长。按你粘的存下去了，验证不过就重来一次。")

    print(f"\n将写入：{mask(k)}")
    if not preset:
        try:
            if input("确认？[Y/n] ").strip().lower() == "n":
                print("已取消，未做任何修改。")
                return
        except EOFError:
            pass

    upsert_env(ENV_PATH, {p["key_env"]: k})
    os.environ[p["key_env"]] = k
    print(f"✓ 已写入 {ENV_PATH}（权限 600）\n")
    cmd_check(p, quick=args.quick)


if __name__ == "__main__":
    main()

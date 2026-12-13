"""书生 API 连通性测试 + 三项核实（任务 A1 / A2）。

用法：
    export INTERN_API_KEY=你的Token
    python3 smoke_test.py                 # ① 最小连通性测试（必须通过）
    python3 smoke_test.py --tools         # ② 核实是否支持 tool_calls（做智能体要用）
    python3 smoke_test.py --timeseries    # ③ 实验：能否处理时序数值输入（长数组）
    python3 smoke_test.py --rpm 3         # ④ 测限流行为：连续 3 次调用，看是否 429

说明：--rpm 请谨慎使用，只发少量请求；本脚本默认只发 1 次。
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request

import config


def post_json(
    messages: list[dict],
    tools: list[dict] | None = None,
    max_tokens: int = 256,
) -> tuple[dict | None, str | None, int]:
    p = config.PROVIDERS[config.ACTIVE_PROVIDER]
    key = os.getenv(p["api_key_env"], "").strip()
    if not key:
        return None, f"环境变量 {p['api_key_env']} 未设置", 0
    url = p["base_url"].rstrip("/") + "/chat/completions"
    payload: dict = {"model": p["model"], "messages": messages, "stream": False, "max_tokens": max_tokens}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "X-Client": config.CLIENT_ID,
        },
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=config.TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8")), None, int((time.time() - t0) * 1000)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:300]
        return None, f"HTTP {exc.code} {exc.reason}｜{body}", int((time.time() - t0) * 1000)
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}", int((time.time() - t0) * 1000)


def show(title: str, ok: bool, detail: str) -> None:
    print(f"[{'通过' if ok else '未通过'}] {title}")
    print(f"    {detail}\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tools", action="store_true", help="核实 tool_calls 支持")
    ap.add_argument("--timeseries", action="store_true", help="实验：时序数值输入")
    ap.add_argument("--rpm", type=int, default=0, help="连续调用次数，用于观察限流（默认 0）")
    args = ap.parse_args()

    p = config.PROVIDERS[config.ACTIVE_PROVIDER]
    print("=" * 78)
    print(f"供应商：{p['label']}\n接口：{p['base_url']}\n模型：{p['model']}\n凭据：{p['api_key_env']}")
    print("=" * 78)

    # ① 连通性
    data, err, ms = post_json([{"role": "user", "content": "请只回答四个字：连接成功"}])
    if err:
        show("① 最小连通性", False, f"{err}（耗时 {ms} ms）")
        return
    content = (data or {}).get("choices", [{}])[0].get("message", {}).get("content", "")
    usage = (data or {}).get("usage", {})
    show("① 最小连通性", bool(content),
         f"返回：{content!r}｜耗时 {ms} ms｜用量 {usage}｜实际模型字段 {data.get('model')}")

    # ② tool_calls
    if args.tools:
        tools = [{
            "type": "function",
            "function": {
                "name": "get_state",
                "description": "查询使用者当前的功能状态",
                "parameters": {"type": "object", "properties": {"label": {"type": "string"}}, "required": []},
            },
        }]
        data2, err2, ms2 = post_json(
            [{"role": "user", "content": "请调用 get_state 工具查询当前状态，不要直接用文字回答。"}], tools
        )
        if err2:
            show("② tool_calls 支持", False, f"报错：{err2}")
        else:
            msg = (data2 or {}).get("choices", [{}])[0].get("message", {})
            calls = msg.get("tool_calls") or []
            show("② tool_calls 支持", bool(calls),
                 f"tool_calls={json.dumps(calls, ensure_ascii=False)[:200]}｜content={msg.get('content')!r}｜{ms2} ms")

    # ③ 时序数值输入实验
    if args.timeseries:
        seq = [round(12 + 3 * ((i % 7) - 3) / 3, 2) for i in range(60)]
        q = (
            "下面是一段脑电 α 功率的 60 个采样点（每秒一个，相对值）：\n"
            f"{seq}\n"
            "请判断这段信号整体是上升、下降还是平稳，只回答一个词。"
        )
        data3, err3, ms3 = post_json([{"role": "user", "content": q}])
        if err3:
            show("③ 时序数值输入", False, f"报错：{err3}")
        else:
            ans = (data3 or {}).get("choices", [{}])[0].get("message", {}).get("content", "")
            show("③ 时序数值输入", bool(ans),
                 f"模型回答：{ans!r}｜{ms3} ms\n"
                 "    注：能读懂数值序列 ≠ 原生时序模态输入。若要在方案里写“直接处理脑电时序”，"
                 "需拿到官方对时序输入格式的说明，否则一律按“本地判状态 + 文本传结果”来写。")

    # ④ 限流观察
    if args.rpm > 0:
        print(f"连续发起 {args.rpm} 次调用（观察 429 与冷却需要）：")
        for i in range(args.rpm):
            _, e, ms = post_json([{"role": "user", "content": f"回复数字 {i}"}])
            print(f"    第 {i + 1} 次：{'成功' if not e else e}（{ms} ms）")
        print("    提示：若中途出现 429，说明免费档限流按分钟计，冷却时间必须保留。\n")

    print("核实结论直接回填执行计划里的 A2 一行即可。")


if __name__ == "__main__":
    main()

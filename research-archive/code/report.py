"""趋势查看 + 自然语言周报生成。

用法：
    python3 report.py --days 7                 # 有 API Key：用大模型写周报
    python3 report.py --days 7 --offline       # 离线：用本地模板写周报（不影响看趋势）

这一条命令同时产出两样东西：
    ① 多日趋势表 —— 长周期管理的证据（评审要的"精细化"落点）
    ② 自然语言周报 —— 纯规则系统做不出来的那部分，也是"AI 不可替代性"最直观的证明
"""

from __future__ import annotations

import argparse
import json

import storage
from llm_client import LLMClient

REPORT_SYSTEM = """你是一位居家训练陪伴助手，负责把结构化的训练统计数据翻译成使用者能看懂的自然语言周报。

写作要求：
1. 200–300 字，口语，第二人称，像跟人说话，不要写成报告体
2. 先说本周做了什么（次数、时长、完成情况），再说状态趋势（比上周好或差在哪里）
3. 指出一个最值得注意的变化，并给一条具体、可执行的建议（说清时间与做法）
4. 不做诊断、不解释疾病、不承诺疗效、不给用药建议
5. 如果数据太少，直说"这一周数据还少，先继续积累"，不要硬编结论
"""


def local_fallback_report(payload: dict, baseline: float) -> str:
    """不依赖大模型的周报模板（降级链第 3 档）：只陈述事实，不做推断。"""
    daily = payload["daily"]
    if not daily:
        return "本周还没有训练记录。先从每天一次、每次 10 分钟开始即可。"
    sessions = sum(d["训练次数"] for d in daily)
    minutes = sum(d["训练分钟"] or 0 for d in daily)
    days_active = len(daily)
    avg_completion = sum((d["完成率"] or 0) for d in daily) / days_active
    labels = payload["state_distribution"]
    main_label = max(labels, key=labels.get) if labels else "未知"
    parts = [
        f"本周你训练了 {days_active} 天、共 {sessions} 次，累计 {minutes:.0f} 分钟，"
        f"完成率约 {avg_completion * 100:.0f}%。",
        f"出现最多的状态是「{main_label}」，个人基线 α/β 比为 {baseline:.2f}。",
    ]
    if days_active >= 3:
        first = daily[-1]["α/β 均值"] or 0
        last = daily[0]["α/β 均值"] or 0
        if last - first > 0.1:
            parts.append("一周下来 α/β 比整体在往上走，说明放松状态的比例在增加。")
        elif first - last > 0.1:
            parts.append("一周下来 α/β 比整体偏低，建议把训练时间提前一点，避开最忙的时段。")
        else:
            parts.append("整体波动不大，保持当前节奏即可。")
    parts.append("（本条为本地模板生成，未调用大模型）")
    return "".join(parts)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subject", default="S001")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()

    conn = storage.connect()
    storage.init_db(conn)
    subject = storage.ensure_subject(conn, args.subject)
    subject_id = subject["id"]

    print("=" * 78)
    print(f"多日趋势　使用者 {args.subject}　最近 {args.days} 天")
    print("=" * 78)
    rows = storage.trend(conn, subject_id, args.days)
    if not rows:
        print("（还没有数据，先跑一次 app_loop.py）")
        return
    print(f"{'日期':<12}{'次数':>5}{'分钟':>8}{'α/β均值':>10}{'主要状态':>10}{'完成率':>8}{'重玩':>6}")
    for r in rows:
        print(
            f"{r['day']:<12}{r['sessions']:>5}{r['minutes']:>8.1f}"
            f"{(r['avg_ratio'] or 0):>10.2f}{(r['dominant_label'] or '-'):>10}"
            f"{(r['completion_rate'] or 0):>8.2f}{r['replay_count']:>6}"
        )

    payload = storage.weekly_digest_payload(conn, subject_id, args.days)
    payload["baseline_ratio"] = subject["baseline_ratio"]

    client = LLMClient(offline=args.offline, on_error=lambda m: print(f"    ⚠️  API 不可用：{m} → 使用本地模板"))
    messages = [
        {"role": "system", "content": REPORT_SYSTEM},
        {
            "role": "user",
            "content": "以下是这位使用者的训练统计（JSON），请据此写周报：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2),
        },
    ]
    fallback = local_fallback_report(payload, subject["baseline_ratio"])
    result = client.complete(messages, fallback)

    print("-" * 78)
    tag = {"api": "✅ 大模型生成", "cache": "🟡 缓存", "template": "🟠 模板", "local": "🔴 本地规则"}[result.level_name]
    print(f"自然语言周报（{tag}，{result.latency_ms} ms）：\n")
    print(result.text)


if __name__ == "__main__":
    main()

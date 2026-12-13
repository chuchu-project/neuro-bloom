#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
seed_week.py —— 一键造出多天模拟数据，用来看多日趋势、周报与主动预警

为什么需要它
------------
`app_loop.py` 每次只能造"当天"的数据，所以第一次跑完，趋势表里只有一行、
看不出任何曲线。长周期管理与主动干预**恰恰只能从多日数据里看出来**，
这个脚本就是为此存在的：它连续调 app_loop.py，把时间锚点挪到过去每一天，
一次跑出一周（或任意天数）的完整历史。

用法
----
    python3 seed_week.py                      # 造最近 7 天，默认"状态逐渐变差"的故事
    python3 seed_week.py --days 14            # 造两周
    python3 seed_week.py --story improve      # 改成"状态逐渐改善"的故事
    python3 seed_week.py --reset              # 先清空数据库再造（会先自动备份）
    python3 seed_week.py --subject S002       # 给另一个匿名使用者造数据

跑完它会直接打印趋势表，并检查是否满足"主动预警"的触发条件。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build_plan(days: int, story: str) -> list[tuple[float, float]]:
    """返回 [(训练分钟数, 状态偏移)]，从最早一天排到今天。

    两条曲线都是线性的，看起来像真实的长周期变化：
      · 训练时长：8 分钟 → 3 分钟（依从性下降）或反向
      · 状态偏移：由偏好 → 偏差（状态走低）或反向
    """
    plan: list[tuple[float, float]] = []
    for i in range(days):
        p = i / max(1, days - 1)              # 0 → 1 的归一化进度
        if story == "improve":
            minutes = 3.0 + 5.0 * p           # 3 → 8
            bias = -0.26 + 0.32 * p           # -0.26 → +0.06
        elif story == "flat":
            minutes = 6.0
            bias = 0.0
        else:                                  # degrade（默认）
            minutes = 8.0 - 5.0 * p           # 8 → 3
            bias = 0.06 - 0.32 * p            # +0.06 → -0.26
        plan.append((round(minutes, 1), round(bias, 3)))
    return plan


def run_day(day: date, minutes: float, bias: float, args) -> tuple[bool, str]:
    cmd = [
        sys.executable, str(ROOT / "app_loop.py"),
        "--subject", args.subject,
        "--scene", args.scene,
        "--minutes", str(minutes),
        "--tick", str(args.tick),
        "--bias", str(bias),
        "--date", day.isoformat(),
        "--hour", str(args.hour),
        "--offline",                            # 造历史数据永远走离线，不烧额度
    ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout)[-800:]
    # 从输出里抓关键信息，拼成一行进度提示
    samples = triggers = base = "?"
    for line in proc.stdout.splitlines():
        if line.startswith("训练结束"):
            samples = line.split("采样")[1].split("条")[0].strip() if "采样" in line else "?"
            triggers = line.split("触发引导")[1].split("次")[0].strip() if "触发引导" in line else "?"
        m = re.search(r"个体基线更新为 α/β = ([\d.]+)", line)
        if m:
            base = m.group(1)
    return True, f"采样 {samples} 条、触发 {triggers} 次、基线 {base}"


def _slope(values: list[float]) -> float:
    """最小二乘拟合斜率（每前进一天，指标变化多少）。"""
    n = len(values)
    if n < 2:
        return 0.0
    mx = sum(range(n)) / n
    my = sum(values) / n
    num = sum((i - mx) * (v - my) for i, v in enumerate(values))
    den = sum((i - mx) ** 2 for i in range(n)) or 1.0
    return num / den


def check_warnings(rows: list) -> list[str]:
    """两类预警：趋势性（缓慢漂移）与突变性（近两天骤降）。

    为什么要分两类：状态标签用的是**自适应基线**，缓慢漂移会被基线吸收掉
    （标签一直是 relax），所以缓慢恶化只能从 α/β 的绝对趋势里看出来；
    而骤降则会同时反映到标签上。两种检测互补，缺一不可。
    """
    msgs: list[str] = []
    if len(rows) < 5:
        return ["数据不足 5 天，先凑够天数再谈趋势"]

    ratios = [r["avg_ratio"] or 0.0 for r in rows]
    mean_ratio = sum(ratios) / len(ratios) or 1.0
    pct_per_day = _slope(ratios) / mean_ratio * 100

    if pct_per_day <= -1.5:
        msgs.append(f"功能状态持续走低：α/β 平均每天降 {abs(pct_per_day):.2f}%"
                    f"（{rows[0]['day']} 的 {ratios[0]:.2f} → {rows[-1]['day']} 的 {ratios[-1]:.2f}）"
                    f" → 建议提前介入，别等到状态标签变差")
    elif pct_per_day >= 1.5:
        msgs.append(f"功能状态稳步改善：α/β 平均每天升 {pct_per_day:.2f}%"
                    f"（{ratios[0]:.2f} → {ratios[-1]:.2f}）→ 当前策略有效，可维持")

    # 突变：近两天相对此前三天骤降
    recent, earlier = rows[-2:], rows[-5:-2]
    r_ratio = sum(r["avg_ratio"] or 0 for r in recent) / len(recent)
    e_ratio = sum(r["avg_ratio"] or 0 for r in earlier) / len(earlier)
    if e_ratio and (r_ratio - e_ratio) / e_ratio < -0.10:
        drop = (e_ratio - r_ratio) / e_ratio * 100
        msgs.append(f"近两天出现突变：α/β 比此前三天低 {drop:.1f}% → 建议主动发起一次放松训练")

    # 依从性
    r_min = sum(r["minutes"] or 0 for r in recent) / len(recent)
    e_min = sum(r["minutes"] or 0 for r in earlier) / len(earlier)
    if e_min and (r_min - e_min) / e_min < -0.25:
        drop = (e_min - r_min) / e_min * 100
        msgs.append(f"训练依从性下降：近两天训练时长比此前三天少 {drop:.1f}%"
                    f" → 建议缩短单次时长、降低启动门槛")

    return msgs or ["未触发预警条件（状态与依从性都还平稳）"]


def main() -> None:
    ap = argparse.ArgumentParser(description="造多天模拟数据，用于趋势与预警演示")
    ap.add_argument("--subject", default="S001", help="使用者匿名代号")
    ap.add_argument("--days", type=int, default=7, help="造多少天（含今天）")
    ap.add_argument("--end", default=None, help="最后一天 YYYY-MM-DD，默认今天")
    ap.add_argument("--story", default="degrade", choices=["degrade", "improve", "flat"],
                    help="数据故事线：degrade 逐渐变差（默认）/ improve 逐渐改善 / flat 平稳")
    ap.add_argument("--scene", default="relax", choices=["relax", "focus", "anxiety"])
    ap.add_argument("--minutes", type=float, default=None, help="固定每天时长（不给则按故事线自动变化）")
    ap.add_argument("--tick", type=float, default=5.0, help="每个采样点代表多少秒")
    ap.add_argument("--hour", type=float, default=20.0, help="每天训练开始的钟点")
    ap.add_argument("--reset", action="store_true", help="先清空数据库再造（会自动备份）")
    ap.add_argument("--seed", type=int, default=20261013, help="随机种子，同一种子结果可复现")
    args = ap.parse_args()

    if args.reset:
        print("先清空数据库（自动备份）…")
        subprocess.run([sys.executable, str(ROOT / "init_db.py"), "--reset"],
                       cwd=ROOT, check=False)

    end = date.fromisoformat(args.end) if args.end else date.today()
    plan = build_plan(args.days, args.story)
    start = end - timedelta(days=args.days - 1)

    print("=" * 78)
    print(f"造数据：使用者 {args.subject}　{args.days} 天　{start} → {end}　故事线 {args.story}")
    print("=" * 78)

    for i, (minutes, bias) in enumerate(plan):
        if args.minutes is not None:
            minutes = args.minutes
        day = start + timedelta(days=i)
        ok, info = run_day(day, minutes, bias, args)
        mark = "✅" if ok else "❌"
        print(f"{mark} [{i + 1}/{len(plan)}] {day}　{minutes:>4.1f} 分钟　偏移 {bias:+.3f}　{info}")
        if not ok:
            print("   出错输出：")
            print("   " + info.replace("\n", "\n   "))
            sys.exit(1)

    # ---------------------------------------------------------------- 看结果
    sys.path.insert(0, str(ROOT))
    import storage  # noqa: E402

    conn = storage.connect()
    rows = storage.trend(conn, storage.ensure_subject(conn, args.subject)["id"], args.days)
    rows = list(reversed(rows))          # trend 是倒序，翻正便于阅读

    print()
    print("=" * 78)
    print("趋势表（v_trend）")
    print("=" * 78)
    print(f"{'日期':<12}{'次数':>4}{'时长(分)':>9}{'α/β':>8}{'主导状态':>10}{'完成率':>8}{'重玩':>5}")
    print("-" * 78)
    for r in rows:
        print(f"{r['day']:<12}{r['sessions']:>4}{r['minutes']:>9.1f}"
              f"{(r['avg_ratio'] or 0):>8.3f}{(r['dominant_label'] or '-'):>10}"
              f"{(r['completion_rate'] or 0):>8.2f}{r['replay_count']:>5}")

    print()
    print("=" * 78)
    print("主动预警检查（门槛刻意设松，只为演示机制）")
    print("=" * 78)
    for m in check_warnings(rows):
        print(f"  · {m}")

    print()
    print("下一步：")
    print(f"  python3 report.py --days {args.days} --subject {args.subject}     # 看自然语言周报")
    print("  python3 init_db.py --check                              # 看每张表有多少行")
    print()


if __name__ == "__main__":
    main()

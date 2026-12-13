"""端到端最小闭环演示。

链路：模拟信号 → 状态判定（本地） → 冷却闸门 → 大模型 / 降级链 → 写库 → 逐日汇总

用法（先跑离线版，确认链路通，再跑真实 API）：
    python3 app_loop.py --offline                 # 不用 API，走降级链
    export INTERN_API_KEY=你的Token
    python3 app_loop.py --minutes 6 --tick 3      # 用书生 API，模拟一次 6 分钟训练
    python3 app_loop.py --minutes 6 --real-interval 0.15   # 放慢节奏，方便录屏
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta

import config
import state_engine
import storage
from llm_client import CooldownGate, LLMClient


def build_history_summary(conn, session_id: int, limit: int = 3) -> str:
    rows = storage.recent_interventions(conn, session_id, limit)
    if not rows:
        return ""
    lines: list[str] = []
    for r in reversed(rows):
        fb = ""
        if r.get("self_report") is not None:
            fb += f"，使用者自评 {r['self_report']}/5"
        if r.get("followed") is not None:
            fb += f"，是否照做：{'是' if r['followed'] else '否'}"
        line = f"- [{r['state_label']}] {r['text'][:40]}…{fb}"
        lines.append(line)
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="NeuroBloom 最小闭环演示")
    ap.add_argument("--subject", default="S001", help="使用者匿名代号")
    ap.add_argument("--scene", default="relax", choices=["relax", "focus", "anxiety"])
    ap.add_argument("--carrier", default="plane", choices=["plane", "vr", "console"])
    ap.add_argument("--minutes", type=float, default=6.0, help="模拟训练时长（分钟）")
    ap.add_argument("--tick", type=float, default=3.0, help="每个采样点代表多少秒")
    ap.add_argument("--real-interval", type=float, default=0.0, help="采样之间真实等待秒数")
    ap.add_argument("--offline", action="store_true", help="强制离线，测试降级链")
    ap.add_argument("--provider", default=None, help="覆盖供应商，如 qwen / glm")
    ap.add_argument("--date", default=None,
                    help="把这次训练锚定到某一天（YYYY-MM-DD），用于造历史数据")
    ap.add_argument("--hour", type=float, default=20.0,
                    help="训练开始的钟点，配合 --date 使用（默认 20 点）")
    ap.add_argument("--bias", type=float, default=0.0,
                    help="模拟信号整体偏移：>0 偏放松、<0 偏焦虑（造趋势故事用）")
    args = ap.parse_args()

    conn = storage.connect()
    storage.init_db(conn)
    subject = storage.ensure_subject(conn, args.subject)
    subject_id = subject["id"]

    started = datetime.now() - timedelta(minutes=args.minutes)
    if args.date:
        # 把时间锚点挪到指定日期，这样能一次造一天、连跑多次造出多日历史
        day = datetime.strptime(args.date, "%Y-%m-%d")
        started = day.replace(hour=int(args.hour), minute=0, second=0, microsecond=0) \
                     - timedelta(minutes=args.minutes)
    session_id = storage.start_session(
        conn, subject_id, scene=args.scene, carrier=args.carrier,
        source_type="sim", planned_minutes=int(round(args.minutes)), started_at=started,
    )

    source = state_engine.SimulatedSignalSource(bias=args.bias)
    estimator = state_engine.StateEstimator(
        baseline_ratio=subject["baseline_ratio"],
        prior_samples=subject["baseline_samples"] or 0,   # 累计值，跨天延续
    )
    gate = CooldownGate()
    client = LLMClient(
        provider=args.provider,
        offline=args.offline,
        cache_lookup=lambda label, mins: storage.find_recent_text(conn, label, mins),
        on_error=lambda msg: print(f"    ⚠️  API 不可用：{msg} → 启用降级"),
    )

    print("=" * 78)
    print(f"训练开始　使用者 {args.subject}　场景 {args.scene}　载体 {args.carrier}")
    print(f"大模型：{client.provider['label']}　凭据：{'已配置' if client.available() else '未配置（将走降级链）'}")
    print("=" * 78)

    steps = max(1, int(args.minutes * 60 / args.tick))
    triggers = 0
    degrade_hist: dict[int, int] = {}

    for i in range(steps):
        ts = started + timedelta(seconds=i * args.tick)
        reading = source.read()
        state = estimator.estimate(reading)
        storage.record_sample(
            conn, session_id, ts, state["alpha"], state["beta"],
            state["ratio"], state["z_dev"], state["label"], state["confidence"],
        )

        ok, reason = gate.should_trigger(ts, state["label"], state["ratio"], state["confidence"])
        flag = f"状态 {state['label']:<8} 置信 {state['confidence']:.2f}  α/β {state['ratio']:.2f}"
        if not ok:
            print(f"[{ts:%H:%M:%S}] {flag}　— {reason}")
        else:
            triggers += 1
            result = client.generate(
                args.scene, state,
                history_summary=build_history_summary(conn, session_id),
                reason=reason,
            )
            degrade_hist[result.level] = degrade_hist.get(result.level, 0) + 1
            storage.log_intervention(conn, session_id, ts, reason, state["label"], state["confidence"], result)
            gate.mark(ts, state["label"], state["ratio"])
            tag = {"api": "✅ 大模型", "cache": "🟡 缓存复用", "template": "🟠 模板兜底", "local": "🔴 纯本地"}[result.level_name]
            print(f"[{ts:%H:%M:%S}] {flag}　→ 触发：{reason}")
            print(f"            {tag}（{result.latency_ms} ms）：{result.text}")

        if args.real_interval:
            time.sleep(args.real_interval)

    # ---- 收尾
    actual_seconds = int(args.minutes * 60)
    storage.end_session(conn, session_id, actual_seconds=actual_seconds, completed=True)
    storage.rollup_day(conn, subject_id, started.strftime("%Y-%m-%d"))
    storage.update_baseline(conn, subject_id, estimator.baseline, estimator.samples)

    total = conn.execute(
        "SELECT COUNT(*) n FROM state_sample WHERE session_id = ?", (session_id,)
    ).fetchone()["n"]
    print("-" * 78)
    print(f"训练结束：采样 {total} 条、触发引导 {triggers} 次、时长 {args.minutes:.1f} 分钟")
    print(f"降级分布：{ {k: v for k, v in sorted(degrade_hist.items())} }　"
          f"（0=API 1=缓存 2=模板 3=纯本地）")
    print(f"个体基线更新为 α/β = {estimator.baseline:.3f}（累计 {estimator.samples} 次校准）")
    print("下一步：python3 report.py --days 7　查看趋势与周报")


if __name__ == "__main__":
    main()

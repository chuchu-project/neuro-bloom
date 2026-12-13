"""NeuroBloom 数据库：一条命令建库 / 体检 / 重置（任务 A5）。

用法：
    python3 init_db.py              # 建库（已存在则只补缺失的表，不动数据）
    python3 init_db.py --check      # 体检：打印每张表的行数 + 最近 5 天趋势
    python3 init_db.py --reset      # 删库重建（会先自动备份成 .bak）
    python3 init_db.py --sql "SELECT * FROM v_trend"   # 直接执行一条查询

为什么单独写这个脚本：
    答辩现场最怕"数据在哪、怎么证明"。这个脚本的作用是让人 10 秒内看到
    库建在哪、有几张表、每张表各存什么、现在有多少行 —— 全部可当场复现。
"""

from __future__ import annotations

import argparse
import shutil
from datetime import datetime

import config
import storage

TABLES = ["subject", "session", "state_sample", "intervention", "feedback", "daily_metric", "v_trend"]

# 每张表"回答什么问题"——答辩时被问到数据设计，照这个念就行
PURPOSE = {
    "subject": "这个人是谁（匿名代号 + 他的个体基线）",
    "session": "他练了几次、每次多久、练完了吗、有没有主动重玩 → 依从性指标的唯一来源",
    "state_sample": "每一段脑波的状态、置信度、相对基线的偏离 → 趋势图的原始素材",
    "intervention": "系统每次开口说了什么、为什么说、走的哪一级降级 → 可解释性 + 鲁棒性证据",
    "feedback": "用户觉得这次引导有没有用、有没有照做 → 复盘闭环",
    "daily_metric": "按天汇总 → 多日趋势、周报、主动预警的数据源",
    "v_trend": "视图：把 daily_metric 拉平成一张可直接出图的宽表",
}


def do_reset() -> None:
    db = config.DB_PATH
    if db.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = db.with_suffix(f".{stamp}.bak")
        shutil.copy2(db, bak)
        db.unlink()
        print(f"已备份旧库 → {bak.name}")
    print(f"旧库已删除，准备重建：{db}")


def do_check() -> None:
    conn = storage.connect()
    print(f"数据库文件：{config.DB_PATH}")
    print(f"文件大小  ：{config.DB_PATH.stat().st_size / 1024:.1f} KB\n")
    print(f"{'表/视图':<16}{'行数':>8}   用途")
    print("-" * 78)
    for t in TABLES:
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"{t:<16}{n:>8}   {PURPOSE[t]}")

    rows = conn.execute("SELECT * FROM v_trend LIMIT 5").fetchall()
    if rows:
        print("\n最近几天的日汇总（v_trend）：")
        print(f"  {'日期':<12}{'次数':>4}{'分钟':>8}{'α/β':>8}  {'主导状态':<10}{'完成率':>7}{'重玩':>5}")
        for r in rows:
            print(f"  {r['day']:<12}{r['sessions']:>4}{r['minutes']:>8.1f}{r['avg_ratio']:>8.3f}  "
                  f"{r['dominant_label']:<10}{(r['completion_rate'] or 0):>7.2f}{r['replay_count']:>5}")
    else:
        print("\n（v_trend 暂无数据 —— 跑一次 app_loop.py 就会有）")

    iv = conn.execute(
        "SELECT degrade_level, COUNT(*) n FROM intervention GROUP BY degrade_level ORDER BY degrade_level"
    ).fetchall()
    if iv:
        names = {0: "第0档 大模型直出", 1: "第1档 缓存复用", 2: "第2档 模板兜底", 3: "第3档 纯本地规则"}
        print("\n干预记录按降级档位分布（现场演示'模型挂了系统照跑'就看这张）：")
        for r in iv:
            print(f"  第{r['degrade_level']}档  {names.get(r['degrade_level'], ''):<18}{r['n']:>4} 条")


def main() -> None:
    ap = argparse.ArgumentParser(description="NeuroBloom 数据库：建库 / 体检 / 重置")
    ap.add_argument("--check", action="store_true", help="只体检，不建库")
    ap.add_argument("--reset", action="store_true", help="删库重建（自动备份）")
    ap.add_argument("--sql", default=None, help="执行一条 SQL 并打印结果")
    args = ap.parse_args()

    if args.reset:
        do_reset()

    # 只体检、或只执行查询时，不碰库结构
    if not args.check and not args.sql:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = storage.connect()
        storage.init_db(conn)
        print(f"建库完成：{config.DB_PATH}")

    if args.sql:
        conn = storage.connect()
        cur = conn.execute(args.sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchall()
        if cols:
            print("  " + " | ".join(f"{c:<14}" for c in cols))
            print("  " + "-" * (17 * len(cols)))
            for r in rows[:20]:
                print("  " + " | ".join(f"{str(v):<14}" for v in r))
            print(f"  （共 {len(rows)} 行）")
        return

    do_check()


if __name__ == "__main__":
    main()

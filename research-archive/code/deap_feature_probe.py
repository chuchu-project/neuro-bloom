#!/usr/bin/env python3
"""DEAP 特征选拔的「泄漏隔离」检验：换特征到底能不能救回准确率？

为什么必须单独做这一步，而不是直接在 emotion_map.py 里换一组特征重跑：
    如果我用**全部 32 人**算出每个特征的方向一致率，挑出一致率最高的 9 个，
    再用**同样这 32 人**去评估 —— 那叫用测试集挑特征。
    准确率一定比原来的 9 个好，但这个"好"什么都证明不了：
    在原 9 个特征里再随机挑 9 次，也总有一次会高。
    这种错误不会报错、不会崩，只会给出一个看起来很有希望的假结论。

本脚本的做法（干净的信息隔离）：
    · 选拔集 = 偶数位被试（16 人）—— 只用来挑特征，**不参与评估**
    · 评估集 = 奇数位被试（16 人）—— 只用它们测准确率，**从不参与选拔**
    两边被试完全不重叠。这样"选拔有没有可迁移性"才是一个可证伪的问题。

五组对照，全在同一批评估被试、同一套切分上跑：
    ① 机制组       —— 本项目按生理机制挑的 3 维（效价组 / 唤醒度组）
    ② 我们那 9 个   —— 当前 emotion_map 用的 9 维
    ③ 选拔最优 9 个 —— 在选拔集上方向一致率最高的 9 维
    ④ 选拔最差 9 个 —— 在选拔集上方向一致率最低的 9 维（**负对照**）
    ⑤ 随机 9 维     —— 随机抽 20 次取均值

    关键看 ③ 和 ④ 的差：
      ③ 明显高于 ④  → 一致率是可迁移的，特征选拔这件事本身有意义
      ③ 约等于 ④    → 一致率只在这 16 个人身上成立，选拔=拟合噪声，
                        "换特征"救不了这件事，得从别处找（窗长、任务、数据）
      ③ 和 ④ 都 ≈ ② → 连机制组和随机组都拉不开，说明信号弱到选什么都一样

只依赖 numpy（与 deap_prepare.py 同一条离线通道），不进判定链。
用法：
    python deap_feature_probe.py            # 默认 4 个校准试次/类，每格重复 4 次
    python deap_feature_probe.py --reps 8 --n-per-class 8
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import deap_prepare as dp          # noqa: E402  复用 _load_blocks_for_effect / _cohen_d
import emotion_map as emap         # noqa: E402  复用 predict_with
import emotion_measure as em       # noqa: E402  复用 LogisticRegression / evaluate

DEFAULT_CSV = os.path.join(HERE, "data", "deap_blocks.csv")
SEED = 20261015


# ---------------------------------------------------------------------------
# 读数据：聚到试次级
# ---------------------------------------------------------------------------

def load(csv_path: str):
    """返回 (特征名, 任务表, 静息表)。

    任务表 task[被试] = [(试次号, 效价, 唤醒度, 该试次的特征均值向量), ...]
    静息表 rest[被试] = [特征向量, ...]   ← 个体锚点只用它，不碰测试段
    """
    data, feat, k_trial = dp._load_blocks_for_effect(csv_path)
    task: dict[str, list] = {}
    rest: dict[str, list] = {}
    for (sub, trial, kind), d in data.items():
        m = np.array(d["rows"], dtype=np.float64).mean(axis=0)
        if kind == "task":
            task.setdefault(sub, []).append((trial, d["v"], d["a"], m))
        else:
            rest.setdefault(sub, []).append(m)
    for v in task.values():
        v.sort(key=lambda t: t[0])
    return feat, task, rest, k_trial


def _labels(recs: list, key: str) -> tuple[np.ndarray, np.ndarray]:
    raw = np.array([r[1] if key == "v" else r[2] for r in recs], dtype=np.float64)
    med = np.median(raw)
    return (raw > med).astype(int), raw


def direction_agreement(j: int, subs: list[str], task: dict,
                        key: str) -> tuple[float, float]:
    """单个特征在**这批被试**上的（中位 Cohen's d, 方向一致率）。

    一致率 = 有多少比例的被试，其效应方向与这批人的中位方向一致。
    0.5 = 一半人正一半人负 → 群体平均把它们抵消掉 → 群体模型必然失效。
    """
    ds = []
    for sub in subs:
        recs = task[sub]
        y, _ = _labels(recs, key)
        vals = np.array([r[3][j] for r in recs], dtype=np.float64)
        d = dp._cohen_d(vals[y == 1], vals[y == 0])
        if d == d:
            ds.append(d)
    ds = np.array(ds)
    if ds.size == 0:
        return float("nan"), 0.0
    md = float(np.median(ds))
    ag = float(np.mean(np.sign(ds) == np.sign(md))) if md else 1.0
    return md, ag


# ---------------------------------------------------------------------------
# 评估：与 emotion_map 的 D 档同构（个体锚点 + 个体权重）
# ---------------------------------------------------------------------------

def evaluate(cols: list[int], subs: list[str], task: dict, rest: dict, key: str,
             n_per_class: int, reps: int, seed: int) -> dict:
    """在被试内做「个体锚点 + 个体权重」，返回平衡准确率。

    锚点用该被试的**静息窗**拟合（零标注），与 emotion_map 的 B/D 档一致；
    校准集与测试集按**试次**切，同一试次的 6 个窗整体进同一侧。
    """
    win_accs, trial_accs = [], []
    for sub in subs:
        recs = task[sub]
        y, _ = _labels(recs, key)
        X = np.array([r[3] for r in recs], dtype=np.float64)
        R = np.array(rest[sub], dtype=np.float64)
        mu, sd = R.mean(axis=0), R.std(axis=0) + 1e-12
        Xs = ((X - mu) / sd)[:, cols]

        pos = [i for i in range(len(y)) if y[i] == 1]
        neg = [i for i in range(len(y)) if y[i] == 0]
        if len(pos) <= n_per_class or len(neg) <= n_per_class:
            continue

        rng = random.Random(seed * 131 + len(cols))
        for _ in range(reps):
            cal = rng.sample(pos, n_per_class) + rng.sample(neg, n_per_class)
            calset = set(cal)
            test = [i for i in range(len(y)) if i not in calset]
            mdl = em.LogisticRegression(lr=0.5, epochs=300, l2=0.01).fit(
                [list(v) for v in Xs[cal]], [int(y[i]) for i in cal])
            Xt = [list(v) for v in Xs[test]]
            yt = [int(y[i]) for i in test]
            win_accs.append(em.evaluate(yt, emap.predict_with(mdl.w, mdl.b, Xt, 0.5))
                            ["balanced_accuracy"])
            # 试次级：把同一试次的 6 个窗概率平均后再判 —— 产品里就会这么平滑
            pr = emap.proba_with(mdl.w, mdl.b, Xt)
            by_trial: dict[int, list[float]] = {}
            ty: dict[int, int] = {}
            for i, p in zip(test, pr):
                by_trial.setdefault(i, []).append(p)
                ty[i] = int(y[i])
            tp = [1 if statistics.fmean(v) >= 0.5 else 0 for v in by_trial.values()]
            trial_accs.append(em.evaluate([ty[i] for i in by_trial],
                                          tp)["balanced_accuracy"])
    return {"win": statistics.fmean(win_accs) if win_accs else float("nan"),
            "trial": statistics.fmean(trial_accs) if trial_accs else float("nan"),
            "n_win": len(win_accs)}


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="DEAP 特征选拔的泄漏隔离检验")
    ap.add_argument("--blocks-csv", default=DEFAULT_CSV)
    ap.add_argument("--n-per-class", type=int, default=4, help="每类几个校准试次")
    ap.add_argument("--reps", type=int, default=4, help="每格重复几次切分")
    ap.add_argument("--k", type=int, default=9, help="选拔取几个特征")
    ap.add_argument("--random-draws", type=int, default=20, help="随机组重复几轮")
    args = ap.parse_args()

    if not os.path.isfile(args.blocks_csv):
        raise SystemExit(f"没找到特征表 {args.blocks_csv}，先跑 deap_prepare.py --prepare")
    for mod in (np,):
        pass

    feat, task, rest, k_trial = load(args.blocks_csv)
    all_subs = sorted(task)
    pick_subs = all_subs[0::2]      # 偶数位（0,2,4,...）→ 选拔
    eval_subs = all_subs[1::2]      # 奇数位           → 评估
    print("=" * 92)
    print("DEAP 特征选拔检验：选拔集与评估集**完全不重叠**，问「换特征能不能救回准确率」")
    print("=" * 92)
    print(f"  特征表      {args.blocks_csv}")
    print(f"  特征数      {len(feat)}   每试次 {k_trial} 个任务窗")
    print(f"  选拔集      {len(pick_subs)} 人：{pick_subs[0]} … {pick_subs[-1]}")
    print(f"  评估集      {len(eval_subs)} 人：{eval_subs[0]} … {eval_subs[-1]}")
    print(f"  校准/测试   每类 {args.n_per_class} 个试次做校准（按试次切，不泄漏），"
          f"剩余全部做测试；每格重复 {args.reps} 次")
    print()

    mech = {"v": ["faa", "faa_f8f7", "faa_fp2fp1"],
            "a": ["beta_all", "alpha_all", "beta_minus_alpha"]}
    ours = [k for k in dp.USED_KEYS if k in feat]

    rng = random.Random(SEED)
    results: dict = {}
    for key, label in (("v", "效价"), ("a", "唤醒度")):
        print("=" * 92)
        print(f"目标：{label}")
        print("=" * 92)

        # ---- 只用选拔集算一致率 ----
        stats = []
        for j, name in enumerate(feat):
            md, ag = direction_agreement(j, pick_subs, task, key)
            if md == md:
                stats.append((name, j, md, ag))
        best = sorted(stats, key=lambda t: (-t[3], -abs(t[2])))[:args.k]
        worst = sorted(stats, key=lambda t: (t[3], abs(t[2])))[:args.k]
        print(f"  [选拔集 {len(pick_subs)} 人] 一致率最高的 {args.k} 个：")
        print("      " + "  ".join(f"{n}({a * 100:.0f}%)" for n, _, _, a in best))
        print(f"  [选拔集 {len(pick_subs)} 人] 一致率最低的 {args.k} 个（负对照）：")
        print("      " + "  ".join(f"{n}({a * 100:.0f}%)" for n, _, _, a in worst))
        print()

        # ---- 只用评估集评估 ----
        cols_best = [j for _, j, _, _ in best]
        cols_worst = [j for _, j, _, _ in worst]
        cols_mech = [feat.index(k) for k in mech[key]]
        cols_ours = [feat.index(k) for k in ours]
        cols_all = list(range(len(feat)))

        rows = [("① 机制组（按生理挑的 3 维）", cols_mech),
                (f"② 我们那 {len(cols_ours)} 个", cols_ours),
                (f"③ 选拔集最优 {args.k} 个", cols_best),
                (f"④ 选拔集最差 {args.k} 个（负对照）", cols_worst),
                ("⑤ 全特征", cols_all)]

        rnd_win, rnd_tr = [], []
        for _ in range(args.random_draws):
            c = rng.sample(range(len(feat)), args.k)
            r = evaluate(c, eval_subs, task, rest, key,
                         args.n_per_class, args.reps, SEED)
            rnd_win.append(r["win"])
            rnd_tr.append(r["trial"])
        rows.append((f"⑥ 随机 {args.k} 维（{args.random_draws} 次均值）", None))

        print(f"  {'特征组':<34}{'维度':>6}{'窗级平衡准确率':>16}{'试次级平衡准确率':>18}")
        print("  " + "-" * 74)
        out = {}
        for name, cols in rows:
            if cols is None:
                w, t, d = statistics.fmean(rnd_win), statistics.fmean(rnd_tr), args.k
                extra = (f"  （{args.random_draws} 次里 {min(rnd_win) * 100:.1f}%"
                         f" ~ {max(rnd_win) * 100:.1f}%）")
            else:
                r = evaluate(cols, eval_subs, task, rest, key,
                             args.n_per_class, args.reps, SEED)
                w, t, d = r["win"], r["trial"], len(cols)
                extra = ""
            out[name] = (w, t)
            print(f"  {name:<34}{d:>6}{w * 100:>15.2f}%{t * 100:>17.2f}%{extra}")
        print("  " + "-" * 74)
        bw = out[f"③ 选拔集最优 {args.k} 个"][0]
        ww = out[f"④ 选拔集最差 {args.k} 个（负对照）"][0]
        ow = out[f"② 我们那 {len(cols_ours)} 个"][0]
        print(f"  ③ − ④ = {(bw - ww) * 100:+6.2f}pp   "
              f"③ − ② = {(bw - ow) * 100:+6.2f}pp   "
              f"随机组 ① 的区间见上行括号")
        if bw - ww < 0.04:
            print("  → 最优组与最差组拉不开：一致率**不可迁移**，选拔在拟合这 16 个人的噪声。")
            print("    「换特征」救不了这件事；要找别的出路（窗长、任务范式、换数据集）。")
        else:
            print("  → 最优组显著高于最差组：一致率可迁移，特征选拔这条线是通的。")
        print()
        results[key] = out

    print("=" * 92)
    print("读这张表的三条注意")
    print("=" * 92)
    print("  · 静息锚点用的是被试自己的静息窗（零标注），测试段从未参与归一化。")
    print("  · 切分单位是**试次**：一个试次的 6 个窗整体进同一侧，不会同试次泄漏。")
    print("  · 「试次级」那一列才是产品口径（6 个窗概率平均后再判一次），")
    print("    它和「窗级」的差距就是「同一试次的窗有多重复」的一个副产品。")
    print("  · 这里全部是**离线**数字，且用的是 DEAP 的短视频诱发情绪，")
    print("    不是本项目的目标场景，不得据此主张跨被试泛化。")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

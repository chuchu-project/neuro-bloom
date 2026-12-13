"""频带—情绪关系核查：α 波和 β 波到底各管什么？

回答的是一个非常具体的问题：
    「情绪分类里，α 和 β 分别对得上哪个维度？光看 α 能判出什么？」

做法不是查文献抄一句话，而是**把每个指标单独拎出来，量它自己的判别力**：
    ① 组间差异（Cohen's d）+ 相关系数 —— 这个指标跟着哪个维度动
    ② 只用这一个特征做二分类的**平衡准确率** —— 它自己够不够用
    ③ 单指标 vs 组合 vs 全特征 —— 加进去有没有增量

对照的两个维度：
    效价 valence（正向 / 非正向）  —— 对应合成数据里的 label
    唤醒 arousal（高 / 低）        —— 对应合成数据里的 arousal

⚠️ 默认跑的是**合成数据**（emotion_measure.synth_records）。
   合成器里 α／β 与两个维度的关系是**人工写进去的**，所以跑出来的
   数字只能证明两件事：代码路径通、方向约定自洽。
   **它不能当作研究结论。** 真实数字必须等接入 DEAP／DREAMER／SEED 后重跑。

   正因如此，本脚本的每一张表都标了数据来源；接真实数据后用 --csv 重跑，
   表格结构完全一样，可以直接对比。

用法：
    python3 band_emotion_probe.py --demo                     合成数据完整核查
    python3 band_emotion_probe.py --demo --subjects 5 --epochs 40
    python3 band_emotion_probe.py --csv my_features.csv      真实特征表
    python3 band_emotion_probe.py --csv my_features.csv --subject-col subject

CSV 格式（必须有表头）：
    subject,valence,arousal,alpha_occ,faa,beta_minus_alpha,theta_minus_beta
    S01,1,1,-0.82,0.19,0.44,-0.61
    ...
    · valence 必填，取值 0/1（1 = 正向）
    · arousal 选填，取值 0/1；没有就不出唤醒那一栏
    · subject 选填，有就同时报跨被试结果
    · 其余列全部当作特征，列名随意（中英文都行）—— 脚本按数值本身算，
      只对「α 类指标」做一次列名识别，用于组合对比那一栏
"""

from __future__ import annotations

import argparse
import csv
import math
import sys

import emotion_measure as em


# ============================================================================
# 第一部分 · 指标命名与分组
# ============================================================================

# 精简特征（compact=True）的 4 个指标，顺序与 extract_features 里一致
COMPACT_NAMES = [
    "α 枕区功率",
    "α 前额不对称 FAA",
    "β−α 对数差",
    "θ−β 对数差",
]

# 说人话的解释（只用于打印，不参与计算）
COMPACT_NOTES = [
    "越高越松弛（α 与皮层激活负相关）",
    "越正越偏趋近／正向，越负越偏回避／负向",
    "越大越激活、紧绷（β 升 α 降）",
    "越大越困倦／走神，越小越专注",
]


def is_alpha_metric(name: str) -> bool:
    """判断某个特征列是不是「α 类」指标。

    中英文列名都要认：FAA 本身是 α 不对称，属于 α 类；
    但「β−α」不含 α 类语义，所以只看开头，不做子串匹配。
    """
    low = name.lower()
    if name.startswith("α"):
        return True
    if low.startswith("alpha") or low.startswith("faa"):
        return True
    return "faa" in low

TARGETS = {
    "valence": "效价（正向 / 非正向）",
    "arousal": "唤醒度（高 / 低）",
}


# ============================================================================
# 第二部分 · 统计量（全部手写，零依赖）
# ============================================================================

def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _sd(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def cohens_d(pos: list[float], neg: list[float]) -> float:
    """效应量：两组均值差，用合并标准差归一。

    为什么不用「差了多少」直接说事：α 功率的量级在人与人之间能差几倍，
    绝对值没有可比性。d 把差异换算成「几个标准差」——
    0.2 小、0.5 中、0.8 大，这是 Cohen 的常用经验刻度。
    """
    if not pos or not neg:
        return 0.0
    n1, n2 = len(pos), len(neg)
    s1, s2 = _sd(pos), _sd(neg)
    pooled = math.sqrt(((n1 - 1) * s1 * s1 + (n2 - 1) * s2 * s2) / max(n1 + n2 - 2, 1))
    if pooled < 1e-12:
        return 0.0
    return (_mean(pos) - _mean(neg)) / pooled


def pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = _mean(xs), _mean(ys)
    num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    dx = math.sqrt(sum((a - mx) ** 2 for a in xs))
    dy = math.sqrt(sum((b - my) ** 2 for b in ys))
    if dx < 1e-12 or dy < 1e-12:
        return 0.0
    return num / (dx * dy)


def point_biserial(values: list[float], labels: list[int]) -> float:
    """点二列相关：一个连续变量和一个 0/1 变量之间的相关。

    数值上就等于皮尔逊相关，但解读不一样 ——
    它回答「这个指标变了，标签跟着变的程度有多大」。0.1 已经算弱相关，
    0.3 在脑电情绪研究里就值得写进方案了。
    """
    return pearson(values, [float(v) for v in labels])


def strength(d: float) -> str:
    a = abs(d)
    if a >= 0.8:
        return "大"
    if a >= 0.5:
        return "中"
    if a >= 0.2:
        return "小"
    return "几乎没有"


# ============================================================================
# 第三部分 · 数据装载
# ============================================================================

def load_synthetic(n_subjects: int, n_epochs: int, seed: int) -> list[dict]:
    """合成数据：把两个维度都拿到手。

    emotion_measure.synth_records 里效价存在 "label" 字段、唤醒存在 "arousal"，
    这里统一成 "valence" / "arousal" 两个维度名，
    免得后面对效价的分析被悄悄跳过（字段名不一致最容易出这种静默错误）。
    """
    records = em.synth_records(n_subjects=n_subjects, n_epochs=n_epochs,
                               seed=seed, compact=True)
    for r in records:
        r["valence"] = r["label"]
    return records


def load_csv(path: str, subject_col: str) -> list[dict]:
    """读真实特征表。第一行必须是表头。"""
    with open(path, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.reader(f) if r and not r[0].startswith("#")]
    if len(rows) < 3:
        raise SystemExit("CSV 至少需要表头 + 2 行数据")

    header = [h.strip() for h in rows[0]]
    lower = [h.lower() for h in header]
    if "valence" not in lower:
        raise SystemExit("表头里找不到 valence 列（必须有，取值 0/1）")

    i_val = lower.index("valence")
    i_aro = lower.index("arousal") if "arousal" in lower else None
    i_sub = lower.index(subject_col) if subject_col in lower else None

    def is_feature(i: int) -> bool:
        if i in (i_val, i_aro, i_sub):
            return False
        return True

    feat_idx = [i for i in range(len(header)) if is_feature(i)]
    feat_names = [header[i] for i in feat_idx]

    records: list[dict] = []
    for r in rows[1:]:
        if len(r) != len(header):
            continue
        try:
            feats = [float(r[i]) for i in feat_idx]
        except ValueError:
            continue          # 非数值行跳过（比如被人手动加了注释）
        lab = int(float(r[i_val]))
        if lab not in (0, 1):
            continue
        rec = {
            "subject": (r[i_sub] if i_sub is not None else "ALL"),
            "label": lab,        # 供 emotion_measure 的协议函数直接使用
            "valence": lab,      # 统一后的维度名
            "features": feats,
        }
        if i_aro is not None:
            arec = int(float(r[i_aro]))
            if arec in (0, 1):
                rec["arousal"] = arec
        records.append(rec)

    if not records:
        raise SystemExit("没有解析出任何有效数据行")

    print(f"  读入 {len(records)} 段，特征 {len(feat_names)} 个")
    print(f"  特征列：" + ", ".join(feat_names))
    print(f"  被试列：" + (subject_col if i_sub is not None else "（无，只做被试内）"))
    return records, feat_names, feat_idx


# ============================================================================
# 第四部分 · 每个特征自己的判别力
# ============================================================================

def per_feature_table(records: list[dict], names: list[str],
                      target: str, k: int, top: int) -> list[dict]:
    """逐个特征算：效应量、相关系数、单特征平衡准确率。

    真实特征表可能有上百列，所以按 |效应量| 排序后只留前 top 个。
    """
    y = [int(r[target]) for r in records]
    out: list[dict] = []
    for i, nm in enumerate(names):
        vals = [r["features"][i] for r in records]
        pos = [v for v, t in zip(vals, y) if t == 1]
        neg = [v for v, t in zip(vals, y) if t == 0]
        res = em.within_subject_protocol([[v] for v in vals], y, k=k)
        out.append({
            "name": nm,
            "d": cohens_d(pos, neg),
            "r": point_biserial(vals, y),
            "bal_acc": res["balanced_accuracy"],
            "cm": res["confusion"],
            "mean_pos": _mean(pos),
            "mean_neg": _mean(neg),
        })
    out.sort(key=lambda r: -abs(r["d"]))
    return out[:top] if top > 0 else out


def print_per_feature(rows: list[dict], target: str, source: str,
                      total: int, k: int) -> None:
    print(f"  —— 对「{TARGETS[target]}」")
    print(f"  {'指标':<24}{'均值(1)':>9}{'均值(0)':>9}{'效应量d':>9}{'强弱':>7}{'相关r':>8}{'单特征平衡准确率':>17}")
    print("  " + "-" * 84)
    for r in rows:
        print(f"  {r['name']:<24}{r['mean_pos']:>9.3f}{r['mean_neg']:>9.3f}"
              f"{r['d']:>9.2f}{strength(r['d']):>7}{r['r']:>8.2f}"
              f"{r['bal_acc'] * 100:>16.1f}%")
    if len(rows) < total:
        print(f"  （共 {total} 个特征，按 |效应量| 排序只列前 {len(rows)} 个）")
    print(f"  数据来源：{source}；单特征平衡准确率 = 只用这一列做被试内 {k} 折，随机基线 50%")
    print()


# ============================================================================
# 第五部分 · 组合对比：单指标 → 组合 → 全特征
# ============================================================================

def combo_table(records: list[dict], names: list[str], target: str,
                k: int) -> list[dict]:
    """比较不同的特征组合能拿到多少平衡准确率。

    组合的选取按**列名开头**判断，不用子串 —— 否则「β−α」会因为字面上
    含「α」被错误地算进 α 组里。
    """
    y = [int(r[target]) for r in records]
    n = len(names)

    sets: list[tuple[str, list[int]]] = [
        (f"只用「{nm}」", [i]) for i, nm in enumerate(names)
    ]
    alpha_only = [i for i, nm in enumerate(names) if is_alpha_metric(nm)]
    if len(alpha_only) > 1:
        sets.append(("两个 α 类指标（" + " + ".join(names[i] for i in alpha_only) + "）",
                     alpha_only))
    sets.append(("全部指标", list(range(n))))

    out: list[dict] = []
    for label, idxs in sets:
        X = [[r["features"][i] for i in idxs] for r in records]
        res = em.within_subject_protocol(X, y, k=k)
        loso = None
        if len({r["subject"] for r in records}) > 2:
            sub_recs = [{"subject": r["subject"], "label": int(r[target]),
                         "features": [r["features"][i] for i in idxs]} for r in records]
            loso = em.loso_protocol(sub_recs)
        out.append({"set": label, "dims": len(idxs), "res": res, "loso": loso})
    return out


def print_combos(rows: list[dict], target: str) -> None:
    print(f"  —— 对「{TARGETS[target]}」")
    print(f"  {'特征组合':<36}{'维数':>5}{'被试内平衡准确率':>17}{'跨被试平衡准确率':>17}")
    print("  " + "-" * 78)
    for r in rows:
        loso = f"{r['loso']['balanced_accuracy'] * 100:>17.1f}%" if r["loso"] else f"{'—':>17}"
        print(f"  {r['set']:<36}{r['dims']:>5}{r['res']['balanced_accuracy'] * 100:>16.1f}%{loso}")
    print()
    singles = [r for r in rows if r["dims"] == 1]
    allset = rows[-1]
    if singles:
        best = max(singles, key=lambda x: x["res"]["balanced_accuracy"])
        print(f"  最强单指标：{best['set']} → 被试内 "
              f"{best['res']['balanced_accuracy'] * 100:.1f}%")
        gain = (allset["res"]["balanced_accuracy"] - best["res"]["balanced_accuracy"]) * 100
        if gain < 1.0:
            print(f"  全指标组合 {allset['res']['balanced_accuracy'] * 100:.1f}%，"
                  f"比最强单指标只高 {gain:+.1f} 个百分点")
            print("  → 说明这个维度基本上由这一个指标承载。这是**可写进方案的结论**：")
            print("    特征少、解释得清、知道为什么准，比堆 132 维更扛得住提问。")
        else:
            print(f"  全指标组合比最强单指标高 {gain:+.1f} 个百分点，"
                  f"说明多指标各自带了独立信息。")
    print()


# ============================================================================
# 第六部分 · 命令行入口
# ============================================================================

def run(records: list[dict], names: list[str], source: str, k: int,
        do_combo: bool, top: int) -> int:
    targets = [t for t in ("valence", "arousal")
               if all(t in r for r in records)]
    if not targets:
        print("  只有一个维度可用")
        targets = ["valence"]

    print("=" * 88)
    print(f"数据来源：{source}")
    print(f"样本：{len(records)} 段；被试：{len({r['subject'] for r in records})} 位；"
          f"特征：{len(names)} 个")
    if source.startswith("合成"):
        print("⚠️  合成数据的 α／β—情绪关系是人工注入的，只能验证代码路径与方向约定，")
        print("    不能作为研究结论。真实数字请用 --csv 接真实特征表后重跑。")
    print("=" * 88)
    print()

    print("【第一部分】单指标：哪个特征跟着哪个维度动")
    print("-" * 88)
    for t in targets:
        rows = per_feature_table(records, names, t, k, top)
        print_per_feature(rows, t, source, len(names), k)

    if do_combo:
        print("【第二部分】组合对比：加上别的指标有没有增量")
        print("-" * 88)
        for t in targets:
            print_combos(combo_table(records, names, t, k), t)

    print("【第三部分】怎么读这张表")
    print("-" * 88)
    print("  1. 效应量 d 看方向与强弱：正 = 标签为 1 时该指标更高。")
    print("     但 d 只说明「两组分布有差别」，不等于「能用它判出来」。")
    print("  2. 相关系数 r 看线性关联强度。脑电领域 r 到 0.3 就值得写。")
    print("  3. 单特征平衡准确率才是「只用它」的真实业绩。")
    print("     —— 常见情形：某个指标 d 很大、单用却只有 60%，")
    print("        说明它对个体有效、但人与人的基准线不一样，必须配个体基线。")
    print("  4. 组合对比里，如果 4 维不比单个指标高多少，")
    print("     就说明这个维度基本上由这一个指标承载 —— 这不是坏事，")
    print("     恰恰是可以写进方案的结论：我们知道自己为什么准。")
    print()
    print("  提醒：以上全部来自被试内协议。跨被试那一列若明显更低，")
    print("        是脑电领域的通病，不要藏，要在方案里主动解释。")
    return 0


def export_csv(records: list[dict], names: list[str], path: str) -> None:
    """把当前数据导成标准特征表，供 --csv 模式读回。

    两个用途：
      ① 拿到真实数据前先跑通 CSV 那一条路，确认列名与格式；
      ② 真实数据要由别人（或另一台机器）处理时，用它统一交接格式。
    """
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["subject", "valence", "arousal"] + names)
        for r in records:
            aro = r.get("arousal", "")
            w.writerow([r["subject"], r["valence"], aro]
                       + ["%.6f" % v for v in r["features"]])
    print(f"  已导出特征表：{path}")
    print(f"  （{len(records)} 行，列：subject, valence, arousal, " +
          ", ".join(names) + "）")
    print()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="α／β 与情绪维度关系的判别力核查",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 --demo 看清表结构，拿到真实数据后用 --csv 重跑同一张表。",
    )
    ap.add_argument("--demo", action="store_true", help="用合成数据跑（默认）")
    ap.add_argument("--csv", metavar="PATH", help="真实特征表（带表头）")
    ap.add_argument("--subject-col", default="subject", help="CSV 里的被试列名")
    ap.add_argument("--subjects", type=int, default=4, help="合成被试数（默认 4）")
    ap.add_argument("--epochs", type=int, default=40, help="每位被试段数（默认 40）")
    ap.add_argument("--seed", type=int, default=42, help="随机种子")
    ap.add_argument("--folds", type=int, default=5, help="被试内折数")
    ap.add_argument("--top", type=int, default=12,
                    help="单特征表最多列几个（按 |效应量| 排序，默认 12；0 = 全列）")
    ap.add_argument("--no-combo", action="store_true", help="跳过组合对比")
    ap.add_argument("--export-csv", metavar="PATH",
                    help="把当前数据导成特征表（合成数据下可用于生成模板）")
    args = ap.parse_args()

    if args.csv:
        records, names, _ = load_csv(args.csv, args.subject_col)
        source = f"外部特征表（{args.csv}）"
        if args.export_csv:
            print("  --export-csv 只在合成数据模式下有效，已忽略。")
    else:
        if not args.demo:
            print("未指定 --csv，按合成数据跑。\n")
        print("正在合成数据并提取特征（纯 Python，请稍候）……")
        records = load_synthetic(args.subjects, args.epochs, args.seed)
        names = list(COMPACT_NAMES)
        source = "合成数据（emotion_measure.synth_records，关系为人工注入）"
        print(f"  完成：{len(records)} 段")
        print()
        print("这 4 个指标的工程含义：")
        for nm, note in zip(COMPACT_NAMES, COMPACT_NOTES):
            print(f"  · {nm:<18}{note}")
        print()
        if args.export_csv:
            export_csv(records, names, args.export_csv)

    return run(records, names, source, args.folds, not args.no_combo, args.top)


if __name__ == "__main__":
    sys.exit(main())

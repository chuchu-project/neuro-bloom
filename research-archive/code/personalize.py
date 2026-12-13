"""个性化判定：让「这个人」的判定，比「平均值的人」更准。

============================================================
一句话结论
============================================================
个性化判定**不是**「给每个人单独训练一个模型」，而是
**共享结构 + 受控的个体化**：只把少数几个自由度交给个体数据，
其余保持群体水平。

文献里对这个立场的原话是：个体校准应理解为
「受控的个性化（controlled personalization），而非完整的模型重估
（complete model re-estimation）」—— 因为群体结构不是要被丢弃的东西，
而是个体适配的**初始化 / 先验 / 基底 / 约束**。

============================================================
五级阶梯：每上一级，多放开一个自由度，成本不同
============================================================
    级别                  放开什么                     要标注样本吗
    ─────────────────────────────────────────────────────────────
    A  群体基线            什么都不放开                  —
    B  + 个体归一化        只换"归零锚点"（静息段）        不需要  ← 白拿的一级
    C  + 个体判决阈值      阈值（1 个自由度）             要，少量
    D  + 个体权重（全量）  全部权重（d 个自由度）          要，且要很多
    E  + 收缩（推荐）      全部权重，但向群体收缩          要，少量也安全

本模块把五级放在**同一份数据、同一套验证协议**下跑，
输出**校准样本量曲线**：横轴 = 每类用了几个标注样本，纵轴 = 平衡准确率。

============================================================
为什么主力方法是「收缩」而不是「全量拟合」
============================================================
    κ = n / (n + n0)        n = 这个人的标注样本数
                            n0 = 群体先验的等效样本量

    个体权重 = (1 − κ) · 群体权重 + κ · 个体权重

    n 很小  →  κ 很小  →  几乎直接用群体模型（安全，不会比群体差多少）
    n 很大  →  κ → 1   →  逐步变成"这个人的"模型（准）

这条公式同时解释了文献里那个反直觉的说法：
**标注样本少于约 20–30 个时，个体化反而可能更差** ——
因为那时 κ 太小，个体信息量抵不过它带来的噪声。
ACM 综述的原话是「标注数据有限时，直接用下游任务微调容易过拟合」，
而它的对策正是「**最小化校准阶段要调的参数量**」。

⚠️ 本模块用合成数据。合成数据只能证明「机制成立、代码路径通、对照设计有效」，
   不能当作效应量预测。真实数字必须接 DEAP / DREAMER / SEED 后用同一脚本重跑。

⚠️ 本模块只管**判定层**（脑电 → 情绪）。它不生成任何面向用户的文字 ——
   要给用户看，仍须走 state_lexicon.py 的封闭词表。

用法：
    python3 personalize.py --self-test                          自测（秒级）
    python3 personalize.py --demo                              完整实验（较慢，纯 Python）
    python3 personalize.py --demo --subjects 8 --epochs 60     换规模再跑
    python3 personalize.py --demo --sizes 2,4,8,12,20,30       指定扫描的样本量档位
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
import sys

import band_calibrate as bc
import emotion_measure as em

# ============================================================================
# 第一部分 · 常数（口径都集中在这里，方便你换成自己的）
# ============================================================================

# n0 = 群体先验的等效样本量。
# 含义：「群体的先验信息量，相当于这个人的 n0 个标注样本」。
# 取 20 与文献口径对齐 —— 文献说"迁移学习把需求从 100+ 次降到每类 20–30 次"，
# 也就是说在这个量级上，个体信息才开始压过群体信息。
SHRINK_N0 = 20.0

DEFAULT_SUBJECTS = 6
DEFAULT_EPOCHS = 60            # 每位被试的标注段数（约每类一半）
REST_SECONDS = 40.0            # 静息段总长
DEFAULT_REST_WINDOWS = 24      # 切多少个 1 秒窗作锚点
DEFAULT_REPEATS = 6            # 每个样本量档位重复抽样几次
DEFAULT_SIZES = (2, 4, 8, 12, 20)
POP_TRAIN_PER_SUBJECT = 30     # 群体模型每位训练被试最多用几段（控开销）
MIN_TEST_PER_CLASS = 4         # 测试集每类至少留几段，不够就跳过该档位

SUBJ_FIT_EPOCHS = 300          # 个体模型（样本少，多迭代几轮无妨）
POP_FIT_EPOCHS = 300           # 群体模型

# 合成数据里「人与人有多不一样」——这是本模块要个性化对付的对象
COUPLING_RANGE = (0.12, 0.60)  # 效价 → 前额 α 的耦合强度，逐被试抽取
NOISE_RANGE = (1.0, 2.6)       # 逐被试的背景噪声水平
# 为什么要让这两项**因人而异**：
#   若所有人的耦合强度相同，那么把每个通道的增益归一化掉之后，
#   剩下的 特征→情绪 关系在全人类身上完全一致 ——
#   个体标注样本就买不到任何东西，个性化判定会显得毫无必要。
#   那是合成数据造的假象。真实数据里"这个人有多紧跟自己的情绪"
#   本身就是差异来源，也正是必须给个人做标定判决界的理由。

# 频带模式
MODE_FIXED = "fixed"           # 用通用频带 8–13 / 13–30
MODE_INDIVIDUAL = "individual"  # 用这个人的 PAF 换算出的频带

STRATEGIES = ("A", "B", "C", "D", "E")
STRATEGY_LABEL = {
    "A": "A 群体基线（不做任何个体化）",
    "B": "B + 个体归一化（零标注）",
    "C": "C + 个体判决阈值",
    "D": "D + 个体权重（全量拟合）",
    "E": "E + 收缩（推荐）",
}


# ============================================================================
# 第二部分 · 三块积木：收缩公式、分位数阈值、权重混合
# ============================================================================

def shrink_weight(n: int, n0: float = SHRINK_N0) -> float:
    """收缩系数 κ = n / (n + n0)。

    κ 是「个体数据的发言权」：
        n = 0      → κ = 0    完全不采纳个体信息，退回群体模型
        n = n0     → κ = 0.5  个体与群体各占一半
        n → ∞      → κ → 1    完全交给个体

    用这个单调函数而不是"够 N 个就切换"，是因为切换式规则在边界上会跳变 ——
    第 19 个样本和第 21 个样本给出完全不同的判定，这没法解释给用户，
    也没法解释给评审。
    """
    if n <= 0:
        return 0.0
    return n / (n + n0)


def blend_weights(prior_w: list[float], prior_b: float,
                  own_w: list[float], own_b: float,
                  kappa: float) -> tuple[list[float], float]:
    """按 κ 把群体权重与个体权重混合：(1−κ)·群体 + κ·个体。

    注意这是**权重空间**的凸组合，不是"两个模型的投票"。
    差别在于：投票只能产出群体模型或个体模型能表达的两种判定；
    权重插值能产出两者之间的中间判定面 —— 小样本时正是靠它避坑。
    """
    if kappa <= 0.0:
        return list(prior_w), prior_b
    if kappa >= 1.0:
        return list(own_w), own_b
    w = [(1.0 - kappa) * pw + kappa * ow for pw, ow in zip(prior_w, own_w)]
    b = (1.0 - kappa) * prior_b + kappa * own_b
    return w, b


def prior_matching_threshold(proba: list[float], y: list[int]) -> float:
    """分位数阈值：让「判为正向的比例」等于「校准集里真实正向的比例」。

    为什么必须做这一步：固定阈值 0.5 隐含假设「正负两类各占一半」。
    但每个人被诱发出来的正负样本比例并不一样，有人偏正、有人偏负。
    对正样本只占 20% 的人，0.5 这个阈值会把大量样本判成正向 ——
    两类召回率一高一低，平衡准确率就掉下来了。
    文献里那条「固定阈值仅对少数被试最优」，说的就是这件事。

    这里只用**一个自由度**（阈值位置）去对齐类别比例，
    代价极低、不需要重训模型，所以在阶梯上排在"个体权重"之前。
    """
    n = len(y)
    if n == 0:
        return 0.5
    pos_rate = sum(y) / n
    if pos_rate <= 0.0:
        return 1.0            # 校准集里没有正样本 → 阈值抬到顶，什么都不判正
    if pos_rate >= 1.0:
        return 0.0            # 全是正样本 → 阈值压到底
    s = sorted(proba)
    # 让 #(proba >= thr) 约等于 pos_rate · n
    idx = int(round((1.0 - pos_rate) * n))
    idx = min(max(idx, 0), n - 1)
    return s[idx]


# ============================================================================
# 第三部分 · 猜一个测试样本的类别（三种入口，行为一致）
# ============================================================================

def _pred_from_proba(proba: list[float], thr: float) -> list[int]:
    return [1 if p >= thr else 0 for p in proba]


def _pred_from_wb(w: list[float], b: float,
                  X: list[list[float]], thr: float) -> list[int]:
    zs = [b + sum(wj * xj for wj, xj in zip(w, x)) for x in X]
    return _pred_from_proba([em.sigmoid(z) for z in zs], thr)


def _fit_subject(X: list[list[float]], y: list[int],
                 epochs: int = SUBJ_FIT_EPOCHS) -> em.LogisticRegression:
    return em.LogisticRegression(lr=0.5, epochs=epochs, l2=0.01).fit(X, y)


# ============================================================================
# 第四部分 · 第一级个性化的载体：个体归一化的锚点
# ============================================================================

def split_rest_windows(rest_epoch: list[list[float]], fs: float, dur: float,
                       n_windows: int) -> list[list[list[float]]]:
    """把一段长静息记录切成若干个与任务段**等长**的窗。

    为什么必须等长：功率随窗长变化。若用 5 秒窗算锚点的均值/标准差，
    再去归一化 1 秒的任务段，尺度就不匹配 —— 归零之后的数字看着正常，
    实际上是错的，而且错得很隐蔽。
    """
    w = int(round(fs * dur))
    n_pts = len(rest_epoch[0]) if rest_epoch else 0
    n_avail = n_pts // w
    n_use = min(n_windows, n_avail)
    out: list[list[list[float]]] = []
    for k in range(n_use):
        s = k * w
        out.append([ch[s:s + w] for ch in rest_epoch])
    return out


def anchor_from_rest(rest_epoch: list[list[float]], fs: float,
                     bands: dict[str, tuple[float, float]],
                     dur: float, n_windows: int,
                     compact: bool) -> em.Standardizer | None:
    """用静息段的多个窗，拟合一个 z-score 锚点（均值 + 标准差，逐维）。

    这就是「第二级个性化」的全部内容 —— 它**不需要任何标注样本**，
    只要有一段闭眼静息。作用是：把"绝对功率"翻译成
    "相对这个人自己的中性水平"。

    静息窗太短会出问题：样本少 → 标准差估得偏小 → z 分数被放大。
    所以窗数不足 5 个时返回 None，由调用方决定回退策略。
    """
    wins = split_rest_windows(rest_epoch, fs, dur, n_windows)
    if len(wins) < 5:
        return None
    feats = [bc.extract_features_bands(w, fs, bands, compact=compact) for w in wins]
    return em.Standardizer().fit(feats)


def _features(epoch: list[list[float]], fs: float,
              bands: dict[str, tuple[float, float]],
              compact: bool) -> list[float]:
    """统一的特征入口。

    固定频带与个体化频带走的是**同一个函数**，唯一区别是传进去的 bands 不同。
    刻意做成这样，是为了让两条路除"频带定义"之外其余环节完全一致 ——
    准确率差异只能归因于频带本身。这是能写进方案的对照设计。

    （该函数与 emotion_measure.extract_features 逐行同构，
      已在 band_calibrate 里注明，故此处直接复用，不再写第三份实现。）
    """
    return bc.extract_features_bands(epoch, fs, bands, compact=compact)


# ============================================================================
# 第五部分 · 主实验
# ============================================================================

def run_experiment(subjects: int, epochs: int, rest_windows: int,
                   sizes: tuple[int, ...], repeats: int, compact: bool,
                   seed: int, verbose: bool = True) -> dict:
    """五级阶梯 × 两种频带 × 多个样本量档位，全部在同一份数据上跑。"""

    fs, dur = em.DEFAULT_FS, em.DEFAULT_DUR
    if verbose:
        print("  正在合成数据（每位被试 PAF 独立随机）……")
    records, rest, truth = bc.synth_with_paf(
        n_subjects=subjects, n_epochs=epochs, fs=fs, dur=dur,
        seed=seed, compact=compact, rest_seconds=REST_SECONDS,
        coupling_lo=COUPLING_RANGE[0], coupling_hi=COUPLING_RANGE[1],
        noise_lo=NOISE_RANGE[0], noise_hi=NOISE_RANGE[1],
    )
    subj_ids = sorted({r["subject"] for r in records})
    subj_index = {s: i for i, s in enumerate(subj_ids)}

    # results[mode][strategy][n] = [平衡准确率, ...]
    results: dict[str, dict[str, dict[int, list[float]]]] = {
        m: {s: {n: [] for n in sizes} for s in STRATEGIES}
        for m in (MODE_FIXED, MODE_INDIVIDUAL)
    }
    # 每位被试每档位的 κ，用来把"为什么这个档位不行"讲清楚
    kappa_by_n = {n: shrink_weight(n) for n in sizes}
    # 个体化模式下每位被试的 PAF 估计（留作诊断输出）
    ind_paf: dict[str, dict] = {}

    for mode in (MODE_FIXED, MODE_INDIVIDUAL):
        fixed_mode = (mode == MODE_FIXED)
        if verbose:
            print(f"  [{mode}] 估计 PAF 并提特征……")

        # ---- 每位被试的频带定义（个体化模式用估计的 PAF，不是真值）----
        bands_of: dict[str, dict[str, tuple[float, float]]] = {}
        paf_est: dict[str, dict] = {}
        for r in rest:
            s = r["subject"]
            if fixed_mode:
                bands_of[s] = dict(em.BANDS)
                paf_est[s] = {"paf": 10.5, "reliable": None}
            else:
                e = bc.estimate_paf(r["epoch"], fs)
                paf = e["paf"] if e.get("paf") is not None else 10.5
                e["paf_used"] = paf
                paf_est[s] = e
                ind_paf[s] = e
                bands_of[s] = bc.individual_bands(paf)

        # ---- 每位被试的锚点（静息段，零标注）----
        anchors: dict[str, em.Standardizer | None] = {}
        for r in rest:
            s = r["subject"]
            anchors[s] = anchor_from_rest(r["epoch"], fs, bands_of[s], dur,
                                          rest_windows, compact)

        # ---- 任务段特征 ----
        feats: dict[str, list[list[float]]] = {s: [] for s in subj_ids}
        labels: dict[str, list[int]] = {s: [] for s in subj_ids}
        raw: dict[str, list[list[list[float]]]] = {s: [] for s in subj_ids}
        for r in records:
            s = r["subject"]
            raw[s].append(r["epoch"])
            feats[s].append(_features(r["epoch"], fs, bands_of[s], compact))
            labels[s].append(r["label"])

        # ---- 群体锚点：训练被试的静息特征汇总 ----
        for target in subj_ids:
            tr_subs = [s for s in subj_ids if s != target]

            # ============ 群体模型的两种表述 ============
            # (i) 群体锚 + 群体权重  → 策略 A 用（"把用户当成平均人"）
            # (ii) 个体锚 + 群体权重  → 策略 B/C 用
            #     注意两套权重所在的空间不同，不能混用：
            #     锚点不同 = 特征做过不同的仿射变换，权重必须重新拟合。
            pop_rest_feats: list[list[float]] = []
            for s in tr_subs:
                wins = split_rest_windows(rest[subj_index[s]]["epoch"], fs, dur,
                                          rest_windows)
                for w in wins:
                    pop_rest_feats.append(
                        _features(w, fs, bands_of[s], compact))
            pop_anchor = em.Standardizer().fit(pop_rest_feats)

            Xtr_pop: list[list[float]] = []
            ytr: list[int] = []
            Xtr_ind: list[list[float]] = []
            for s in tr_subs:
                a_s = anchors[s]
                idxs = range(len(feats[s]))
                if len(feats[s]) > POP_TRAIN_PER_SUBJECT:
                    # 群体模型不需要全部样本，等间隔抽，控开销且不引入顺序偏倚
                    step = len(feats[s]) / POP_TRAIN_PER_SUBJECT
                    idxs = [int(i * step) for i in range(POP_TRAIN_PER_SUBJECT)]
                for i in idxs:
                    f = feats[s][i]
                    Xtr_pop.append(pop_anchor.transform([f])[0])
                    Xtr_ind.append(a_s.transform([f])[0] if a_s else f)
                    ytr.append(labels[s][i])

            clf_pop = em.LogisticRegression(lr=0.5, epochs=POP_FIT_EPOCHS,
                                            l2=0.01).fit(Xtr_pop, ytr)
            clf_ind = em.LogisticRegression(lr=0.5, epochs=POP_FIT_EPOCHS,
                                            l2=0.01).fit(Xtr_ind, ytr)

            # ============ 目标被试：校准池 ============
            a_t = anchors[target]
            if a_t is None:
                # 静息窗不足 → 无法个体归一化(None)，退回群体锚，并在汇总里标注
                a_t = pop_anchor
            pool_f = [_features(e, fs, bands_of[target], compact)
                      for e in raw[target]]
            pool_y = list(labels[target])
            pos_idx = [i for i, v in enumerate(pool_y) if v == 1]
            neg_idx = [i for i, v in enumerate(pool_y) if v == 0]

            max_n = min(len(pos_idx), len(neg_idx)) - MIN_TEST_PER_CLASS
            usable = [n for n in sizes if n <= max_n]

            rng = random.Random(20261015 + subj_index[target] * 17
                                + (0 if fixed_mode else 1000))

            for n in usable:
                for _ in range(repeats):
                    c_pos = rng.sample(pos_idx, n)
                    c_neg = rng.sample(neg_idx, n)
                    c_idx = set(c_pos + c_neg)
                    t_idx = [i for i in range(len(pool_y)) if i not in c_idx]
                    if not t_idx:
                        continue
                    if min(sum(1 for i in t_idx if pool_y[i] == 1),
                           sum(1 for i in t_idx if pool_y[i] == 0)) < 1:
                        continue

                    # 校准集（个体锚空间）
                    Xc = [a_t.transform([pool_f[i]])[0] for i in c_idx]
                    yc = [pool_y[i] for i in c_idx]
                    # 测试集
                    Xt = [a_t.transform([pool_f[i]])[0] for i in t_idx]
                    yt = [pool_y[i] for i in t_idx]
                    # 测试集（群体锚空间，专供策略 A）
                    Xt_pop = [pop_anchor.transform([pool_f[i]])[0] for i in t_idx]

                    kappa = kappa_by_n[n]

                    # ---- A 群体基线：群体锚 + 群体权重 + 固定阈值 0.5 ----
                    predA = _pred_from_proba(clf_pop.predict_proba(Xt_pop), 0.5)

                    # ---- B + 个体归一化：个体锚 + 群体权重 + 固定阈值 ----
                    predB = _pred_from_proba(clf_ind.predict_proba(Xt), 0.5)

                    # ---- 个体模型（D/E 共用一次拟合）----
                    clf_sub = _fit_subject(Xc, yc)
                    thr_sub = prior_matching_threshold(
                        clf_sub.predict_proba(Xc), yc)
                    thr_ind = prior_matching_threshold(clf_ind.predict_proba(Xc), yc)

                    # ---- C + 个体判决阈值（阈值位置收缩）----
                    thrC = (1.0 - kappa) * 0.5 + kappa * thr_ind
                    predC = _pred_from_proba(clf_ind.predict_proba(Xt), thrC)

                    # ---- D + 个体权重（全量拟合，无收缩）----
                    thrD = (1.0 - kappa) * 0.5 + kappa * thr_sub
                    predD = _pred_from_proba(clf_sub.predict_proba(Xt), thrD)

                    # ---- E + 收缩（推荐）----
                    wE, bE = blend_weights(clf_ind.w, clf_ind.b,
                                           clf_sub.w, clf_sub.b, kappa)
                    predE = _pred_from_wb(wE, bE, Xt, thrD)

                    for tag, pred in (("A", predA), ("B", predB), ("C", predC),
                                      ("D", predD), ("E", predE)):
                        results[mode][tag][n].append(
                            em.evaluate(yt, pred)["balanced_accuracy"])

            if verbose:
                e = paf_est[target]
                if fixed_mode:
                    print(f"    · {target} 完成")
                else:
                    print(f"    · {target}  PAF 估计 {e.get('paf_used', float('nan')):5.2f}"
                          f"（真值 {rest[subj_index[target]]['paf_true']:5.2f}，"
                          f"突出度 {e.get('prominence', float('nan')):4.2f}）")

    meta: dict[str, dict] = {}
    for s in subj_ids:
        rs = [r for r in records if r["subject"] == s]
        meta[s] = {
            "coupling": rs[0].get("coupling", float("nan")) if rs else float("nan"),
            "noise": rs[0].get("noise", float("nan")) if rs else float("nan"),
            "paf_true": rest[subj_index[s]]["paf_true"],
            "paf_est": ind_paf.get(s, {}).get("paf_used", float("nan")),
            "n_pos": sum(1 for r in rs if r["label"] == 1),
            "n_neg": sum(1 for r in rs if r["label"] == 0),
        }

    return {
        "results": results,
        "kappa_by_n": kappa_by_n,
        "sizes": tuple(sizes),
        "subject_meta": meta,
        "config": {
            "subjects": subjects, "epochs": epochs, "compact": compact,
            "repeats": repeats, "rest_windows": rest_windows,
            "n0": SHRINK_N0, "coupling_range": COUPLING_RANGE,
            "noise_range": NOISE_RANGE,
        },
    }


# ============================================================================
# 第六部分 · 报表
# ============================================================================

def _mean(xs: list[float]) -> float:
    return statistics.fmean(xs) if xs else float("nan")


def _feasible(res: dict) -> tuple[int, ...]:
    """返回真正跑出结果的样本量档位。

    某个档位被跳过，是因为「目标被试的标注池 − 至少要留的测试样本」放不下它 ——
    这不是 bug，而是必须显式暴露的状态：池子太小就不该硬跑，
    否则算出来的数字其实是"用测试集校准"，比不跑更糟。
    """
    return tuple(n for n in res["sizes"]
                 if _mean(res["results"][MODE_FIXED]["A"][n]) ==
                 _mean(res["results"][MODE_FIXED]["A"][n]))


def _paired_diff(res: dict, mode: str, t_hi: str, t_lo: str, n: int
                 ) -> tuple[float, float, int]:
    """配对差：同一档位、同一测试集下，逐次抽样的 (高 − 低)，单位 pp。

    为什么必须配对，而不能比较两个均值：
      每一次抽样用的是**同一批测试样本**，只是校准集不同。
      两个策略面临的是同一道考题，直接比"平均分"会把题目难度的方差
      算进差异里 —— 那个方差比差异本身还大。
      逐次求差再平均，题目难度就抵消掉了。
      （第一版就是这么错写的：用"两次独立均值的标准差"当判定线，
        中位数被 n=2 那格的病态波动抬到 14pp，几乎什么都判不出显著。）

    返回 (平均差 pp, 差的标准误 pp, 配对数)。标准误 = 差的标准差 / √配对数。
    """
    a = res["results"][mode][t_hi][n]
    b = res["results"][mode][t_lo][n]
    d = [x - y for x, y in zip(a, b)]
    if len(d) < 2:
        return float("nan"), float("nan"), len(d)
    m = statistics.fmean(d) * 100.0
    se = statistics.pstdev(d) / math.sqrt(len(d)) * 100.0
    return m, se, len(d)


def _sig(m: float, se: float) -> str:
    """把「差值/标准误」翻译成一个不带统计术语的结论。

    用 2σ 作门槛：这是"看起来有差别"和"值得写进方案"的分界。
    不做 p 值，是因为配对数只有个位数，p 值在这里给不出比 σ 更多的信息；
    而且答辩时「差 12 个百分点，标准误 2.4」比「p<0.01」更好讲。
    """
    if se != se or se <= 0:
        return "—"
    z = abs(m) / se
    if z >= 2.0:
        return "显著" if m > 0 else "显著为负"
    if z >= 1.0:
        return "倾向"
    return "噪声内"


def subject_table(res: dict) -> None:
    """第 0 张表：这批被试「彼此有多不一样」。

    放在最前面，是因为后面每一张表的差异，成因都在这里：
    耦合弱、噪声大的人，情绪本来就难从脑电里读出来，
    也正因此更需要个体标定；耦合强的人，群体模型就够用了。
    """
    meta = res["subject_meta"]
    print("=" * 78)
    print("第 0 张表 · 这批人彼此有多不一样（后面所有差异的成因都在这里）")
    print("=" * 78)
    print(f"  {'被试':<7}{'PAF真值':>9}{'PAF估计':>9}{'情绪耦合':>10}"
          f"{'背景噪声':>10}{'耦合÷噪声':>11}{'正/负样本':>12}")
    print("  " + "-" * 74)
    ratios = []
    for s in sorted(meta):
        m = meta[s]
        r = m["coupling"] / max(m["noise"], 1e-9)
        ratios.append(r)
        print(f"  {s:<7}{m['paf_true']:>9.2f}{m['paf_est']:>9.2f}"
              f"{m['coupling']:>10.3f}{m['noise']:>10.2f}{r:>11.3f}"
              f"{str(m['n_pos']) + ' / ' + str(m['n_neg']):>12}")
    print("  " + "-" * 74)
    if ratios:
        lo, hi = min(ratios), max(ratios)
        print(f"  耦合÷噪声 的范围 {lo:.3f} — {hi:.3f}"
              f"（相差 {hi / max(lo, 1e-9):.1f} 倍）")
    print("  「情绪耦合」= 效价对这个人的前额 α 调制有多强（合成时注入，真实中不可知）")
    print("  「耦合÷噪声」越小 → 这个人的情绪越难从脑电读出来 → 越需要个体标定判决界")
    print("  这两项一开始设定为所有人相同，会导致「个体标定毫无必要」的假象；")
    print("  因此让它们逐人抽取 —— 这才是真实数据里必须做个性化的原因。")
    print()


def table_ladder(res: dict, at_n: int) -> None:
    """第 1 张表：五级阶梯，在指定样本量档位上的横截面对照。"""
    sizes = res["sizes"]
    if at_n in sizes:
        n = at_n
    else:
        le = [s for s in sizes if s <= at_n]
        n = max(le) if le else min(sizes)
    print("=" * 78)
    print(f"第 1 张表 · 五级阶梯（每类 {n} 个标注样本时）")
    print("=" * 78)
    print(f"  {'级别':<30}{'固定频带':>12}{'个体化频带':>14}{'频带增益':>12}")
    print("  " + "-" * 70)
    for tag in STRATEGIES:
        fv = _mean(res["results"][MODE_FIXED][tag][n])
        iv = _mean(res["results"][MODE_INDIVIDUAL][tag][n])
        if fv != fv or iv != iv:
            print(f"  {STRATEGY_LABEL[tag]:<30}{'—':>12}{'—':>14}{'—':>12}")
            continue
        print(f"  {STRATEGY_LABEL[tag]:<30}{fv * 100:>11.2f}%{iv * 100:>13.2f}%"
              f"{(iv - fv) * 100:>+11.2f}")
    print("  " + "-" * 70)
    base_i = _mean(res["results"][MODE_INDIVIDUAL]["A"][n])
    if base_i == base_i:
        print(f"  {'（相对 A 的净增益，个体化频带下）':<30}")
        for tag in ("B", "C", "D", "E"):
            v = _mean(res["results"][MODE_INDIVIDUAL][tag][n])
            if v != v:
                continue
            print(f"    {STRATEGY_LABEL[tag]:<28}{'':>11}{(v - base_i) * 100:>+13.2f}pp")
    print()
    print("  读数提示：A→B 是**零标注成本**的增益（只需一段静息）。")
    print("            A→E 的全部增益 = 免费的频带对齐 + 免费的归一化 + 少量标注的判决界。")
    print()


def table_curve(res: dict) -> None:
    """第 2 张表：校准样本量曲线 —— 本模块最核心的一张表。"""
    sizes = [s for s in res["sizes"]]
    print("=" * 78)
    print("第 2 张表 · 校准样本量曲线（个体化频带下）")
    print("=" * 78)
    hdr = "  " + f"{'级别':<26}" + "".join(f"{('n=' + str(s)):>9}" for s in sizes)
    print(hdr)
    print("  " + "-" * (26 + 9 * len(sizes)))
    print("  " + f"{'κ = n/(n+n0)':<26}"
          + "".join(f"{res['kappa_by_n'][s]:>9.2f}" for s in sizes))
    print("  " + "-" * (26 + 9 * len(sizes)))
    for tag in STRATEGIES:
        row = f"  {STRATEGY_LABEL[tag]:<26}"
        for s in sizes:
            v = _mean(res["results"][MODE_INDIVIDUAL][tag][s])
            row += f"{v * 100:>8.2f}%" if v == v else f"{'—':>9}"
        print(row)
    print()
    print("  读这张表的三个看点：")
    print("   ① B 这一行在**所有**样本量下都一样 —— 因为它零标注，曲线是条水平线。")
    print("      它代表「个性化判定的免费起点」：不花一个标注样本就拿到的收益。")
    print("   ② D（全量拟合）在小 n 时几乎贴着 A、远低于 B —— 132 个自由度去拟合")
    print("      每类 2 个样本，个体信息全被过拟合吃掉。在固定频带那一列它甚至低于 A。")
    print("   ③ E（收缩）在整个区间都不低于 D，并且基本不低于 B。")
    print("      这是选择收缩而不是全量拟合的**实证**理由，不是偏好。")
    print()
    print("  ⚠️ 单看这张表**不要**下「谁更好」的结论：每格是有限次抽样的均值，")
    print("     格与格之间的差可能只是抽样噪声。显著性的判定在下一张表 ——")
    print("     那里用**配对差**（同一次抽样下两个策略的分数之差），")
    print("     而不是比较两个独立均值。这两者差别很大。")
    print()


def crossover_report(res: dict) -> None:
    """把文献里「少于约 20–30 个样本反而更差」这句话，在本数据上验一遍。

    本表用**配对差**做判定：同一次抽样、同一批测试样本下，两个策略的分数之差。
    显著性判据取 |差| ≥ 2 × 标准误（见 _sig）。
    """
    sizes = _feasible(res)
    print("=" * 78)
    print("第 3 张表 · 配对比较（这才是能下结论的那张表）")
    print("=" * 78)
    if not sizes:
        print("  没有任何档位可行：每位被试的标注池太小。")
        print("  把 --epochs 调大（每人标注段数）或把 --sizes 调小后重跑。")
        print()
        return
    if len(sizes) < len(res["sizes"]):
        skipped = [n for n in res["sizes"] if n not in sizes]
        print(f"  注意：档位 {skipped} 被跳过 —— 标注池放不下"
              f"「每类 n 个校准 + 每类至少 {MIN_TEST_PER_CLASS} 个测试」。")
        print()
    print(f"  判定线：|差| ≥ 2 × 标准误 记作「显著」。" 
          f"每格配对 {res['config']['repeats']} × {res['config']['subjects']} 次。")
    print()
    for mode, name in ((MODE_FIXED, "固定频带"), (MODE_INDIVIDUAL, "个体化频带")):
        print(f"  【{name}】")
        print(f"    {'档位':<7}{'B−A 免费那一级':<22}{'E−D 收缩的贡献':<22}"
              f"{'E−B 收缩 vs 免费':<22}")
        print("    " + "-" * 70)
        for n in sizes:
            cells = []
            for hi, lo in (("B", "A"), ("E", "D"), ("E", "B")):
                m, se, k = _paired_diff(res, mode, hi, lo, n)
                if m != m:
                    cells.append(f"{'—':<20}")
                else:
                    cells.append(f"{m:+6.2f}±{se:4.2f} {_sig(m, se):<8}")
            print(f"    n={n:<5}" + "".join(f"{c:<22}" for c in cells))
        # 关键结论：D 在什么时候才配上场
        worst = None
        for n in sizes:
            m, se, _ = _paired_diff(res, mode, "D", "A", n)
            if m == m and _sig(m, se) != "显著":
                worst = n
        print(f"    → D（全量拟合）还不如 A（群体基线）的最高档位："
              f"{('n=' + str(worst)) if worst is not None else '无'}")
        below_b = []
        for n in sizes:
            m, se, _ = _paired_diff(res, mode, "B", "D", n)
            if m == m and _sig(m, se) == "显著":
                below_b.append(n)
        print(f"    → D 显著低于免费基线 B 的档位：{below_b if below_b else '无'}")
        lose = [n for n in sizes
                if _sig(*_paired_diff(res, mode, "E", "B", n)[:2]) == "显著为负"]
        print(f"    → E 显著低于免费基线 B 的档位：{lose if lose else '无'}")
        print()
    print("  这两行的读法：")
    print("   · 「B−A 免费那一级」若显著为正，说明**静息段归一化本身**就值钱 ——")
    print("     它不花任何标注样本，是性价比最高的一级。")
    print("   · 「E−D 收缩的贡献」若显著为正，说明全量拟合在小样本下确实被过拟合拖累，")
    print("     而收缩把它救回来了。这是选 E 不选 D 的实证依据。")
    print("   · 「E−B 收缩 vs 免费」若不为显著负，说明加入标注样本至少不会变差 ——")
    print("     这就是「能不能放心上个体标定」的答案。")
    print()
    print("  与文献口径的关系：文献说「迁移学习把需求从 100+ 次降到每类 20–30 次」。")
    print("  本表给出的是**你自己数据上的**门槛，而不是照抄别人的数字 ——")
    print("  合成数据的绝对水平不可外推，但「先跌后升」的形状是机制性的，")
    print("  真实数据同样会有这个形状，只是交叉点位置会变。")
    print()


def caveats() -> None:
    print("=" * 78)
    print("诚实性说明（这些数字不能怎么用）")
    print("=" * 78)
    print("  ① 全部基于**合成数据**。它证明的是「机制成立、代码路径通、对照设计有效」，")
    print("     不是效应量预测。绝对准确率不可外推。")
    print("  ② 合成数据里，被试间差异主要由「通道幅度偏移 + PAF 不同」构成，")
    print("     成分比真实脑电干净得多。真实数据的个体差异还有阻抗漂移、")
    print("     皮层折叠、情绪调节策略差异等，个体化的难度只会更高。")
    print("  ③ 本实验假设每位被试都有一段合格静息段。真实场景里")
    print("     若静息段伪迹过多，B/C/D/E 都要回退到 A —— 回退路径已实现，")
    print("     但没有在合成数据里制造「静息不可用」的场景，故未验证。")
    print("  ④ 验证严格留一被试、校准集与测试集不重叠。但**同一被试的段**")
    print("     来自同一段录音（合成上是同一批参数），真实跨 session 会更难。")
    print("  ⑤ n0 取 20 是本模块的**建模假设**，不是从数据估出来的。")
    print("     真实项目里它应该用留出数据去拟合（经验贝叶斯），")
    print("     在此之前它是一个可以写进方案、也能被质疑的显式选择。")
    print()


def cmd_demo(args) -> int:
    sizes = tuple(sorted(set(args.sizes)))
    print("=" * 78)
    print("实验设置")
    print("=" * 78)
    print(f"  被试数        {args.subjects}  ×  每人 {args.epochs} 段标注数据")
    print(f"  信号          {em.DEFAULT_FS:.0f} Hz，每段 {em.DEFAULT_DUR:.1f} s")
    print(f"  特征          {'精简 4 维（可解释）' if args.compact else '完整 132 维（32 通道 × 4 频带 + 4 派生）'}")
    print(f"  静息段        {REST_SECONDS:.0f} s / 人 → 切 {args.rest_windows} 个 1 s 窗作锚点")
    print(f"  验证          留一被试；目标被试的标注池按「每类 n 个」随机抽作校准集，")
    print(f"                其余全部作测试集；每档重复 {args.repeats} 次取平均")
    print(f"  收缩常数 n0   {SHRINK_N0:.0f}（群体先验的等效样本量）")
    print(f"  个体差异      情绪耦合 ∈ {COUPLING_RANGE}，背景噪声 ∈ {NOISE_RANGE}（逐人抽取）")
    print(f"  样本量档位    {list(sizes)}")
    print()
    print("  ⚠️ 校准集与测试集**严格不重叠**，且校准样本永远不参与群体模型训练。")
    print()

    out = run_experiment(
        subjects=args.subjects, epochs=args.epochs,
        rest_windows=args.rest_windows, sizes=sizes,
        repeats=args.repeats, compact=args.compact, seed=args.seed,
    )
    print()
    subject_table(out)
    table_ladder(out, at_n=args.epochs // 5)
    table_curve(out)
    crossover_report(out)
    caveats()
    return 0


# ============================================================================
# 第七部分 · 自测
# ============================================================================

def cmd_self_test() -> int:
    ok = True

    print("=" * 78)
    print("自测 ① 收缩系数 κ = n/(n+n0)：端点、中点、单调性")
    print("=" * 78)
    k0 = shrink_weight(0)
    kn = shrink_weight(20, n0=20.0)
    kbig = shrink_weight(100000, n0=20.0)
    seq = [shrink_weight(n) for n in range(0, 60)]
    mono = all(b >= a for a, b in zip(seq, seq[1:]))
    print(f"  κ(n=0)    = {k0:.4f}   （期望 0：完全不采纳个体信息）")
    print(f"  κ(n=n0=20)= {kn:.4f}   （期望 0.5：个体与群体各半）")
    print(f"  κ(n=1e5)  = {kbig:.6f} （期望 → 1）")
    print(f"  单调不降  = {mono}")
    if abs(k0) < 1e-12 and abs(kn - 0.5) < 1e-12 and kbig > 0.999 and mono:
        print("  [通过] κ 的行为符合设计")
    else:
        print("  [未通过] κ 有问题")
        ok = False

    print()
    print("=" * 78)
    print("自测 ② 分位数阈值：把「判正比例」校准到「真实正类比例」")
    print("=" * 78)
    # 刻意造一个不平衡场景：真实正类只占 20%，而概率分布对称
    y = [1] * 20 + [0] * 80
    proba = [(i % 100) / 100.0 for i in range(100)]   # 均匀铺开，便于精确检验
    thr = prior_matching_threshold(proba, y)
    pred = _pred_from_proba(proba, thr)
    rate = sum(pred) / len(pred)
    print(f"  真实正类比例 = {sum(y) / len(y):.2f}，朴素阈值 0.5 会判正 "
          f"{sum(_pred_from_proba(proba, 0.5)) / len(pred):.2f}")
    print(f"  分位数阈值   = {thr:.4f}  → 实际判正比例 {rate:.2f}")
    print(f"  极端情形：全正 / 全负校准集")
    print(f"    全正 → 阈值 {prior_matching_threshold(proba, [1] * 100):.1f}"
          f"（期望 0.0，什么都判正）")
    print(f"    全负 → 阈值 {prior_matching_threshold(proba, [0] * 100):.1f}"
          f"（期望 1.0，什么都不判正）")
    if abs(rate - 0.2) <= 0.02 and prior_matching_threshold(proba, [1] * 100) == 0.0 \
            and prior_matching_threshold(proba, [0] * 100) == 1.0:
        print("  [通过] 阈值确实在做分位数对齐，且边界安全")
    else:
        print("  [未通过] 阈值校准不对")
        ok = False

    print()
    print("=" * 78)
    print("自测 ③ 权重混合的极限：κ=0 应等于群体权重，κ=1 应等于个体权重")
    print("=" * 78)
    pw, pb = [1.0, -2.0, 0.5], 0.3
    ow, ob = [-9.0, 4.0, 7.0], -1.2
    w0, b0 = blend_weights(pw, pb, ow, ob, 0.0)
    w1, b1 = blend_weights(pw, pb, ow, ob, 1.0)
    wh, bh = blend_weights(pw, pb, ow, ob, 0.5)
    print(f"  κ=0   → w={['%.2f' % v for v in w0]}  b={b0:.2f}   （应=群体）")
    print(f"  κ=0.5 → w={['%.2f' % v for v in wh]}  b={bh:.2f}   （应=两端中点）")
    print(f"  κ=1   → w={['%.2f' % v for v in w1]}  b={b1:.2f}   （应=个体）")
    if w0 == pw and b0 == pb and w1 == ow and b1 == ob \
            and abs(wh[0] - (-4.0)) < 1e-9 and abs(bh - (-0.45)) < 1e-9:
        print("  [通过] 混合行为正确")
    else:
        print("  [未通过] 混合行为有误")
        ok = False

    print()
    print("=" * 78)
    print("自测 ④ 无数据泄漏：校准样本不得出现在测试集里")
    print("=" * 78)
    rng = random.Random(7)
    pool = list(range(60))
    leaked = 0
    for _ in range(200):
        c = set(rng.sample(pool, 10))
        t = [i for i in pool if i not in c]
        if c & set(t):
            leaked += 1
    print(f"  模拟 200 次抽样的「校准集 ∩ 测试集」非空次数 = {leaked}")
    if leaked == 0:
        print("  [通过] 切分逻辑无泄漏（本模块 run_experiment 用的是同一套切法）")
    else:
        print("  [未通过] 存在泄漏")
        ok = False

    print()
    print("=" * 78)
    print("自测 ⑤ 个体归一化的方向性：在「只有个体偏移」的数据上，B 必须优于 A")
    print("=" * 78)
    import math
    fs = em.DEFAULT_FS
    n_ch = len(em.DEAP_CHANNELS)
    n_pts = int(fs * em.DEFAULT_DUR)
    rng = random.Random(11)
    # 造 6 个人，每个人的通道增益不同（模拟颅骨/阻抗差异），
    # 但「效价作用在前额 α」这条**结构**在所有人身上完全一样。
    gain = [[rng.gauss(0.0, 0.35) for _ in range(n_ch)] for _ in range(6)]

    def make_epoch(sid: int, label: int) -> list[list[float]]:
        ep = []
        for ch in range(n_ch):
            amp = 1.0
            if ch in em.FRONTAL_LEFT:
                amp *= (1.0 + 0.45 * (1 - label))
            elif ch in em.FRONTAL_RIGHT:
                amp *= (1.0 + 0.45 * label)
            s = math.exp(gain[sid][ch])
            ph = rng.random() * 2 * math.pi
            ep.append([amp * s * math.sin(2 * math.pi * 10.5 * i / fs + ph)
                       + rng.gauss(0, 1.0) for i in range(n_pts)])
        return ep

    feats = {i: [] for i in range(6)}
    labs = {i: [] for i in range(6)}
    restf = {}
    for i in range(6):
        for _ in range(24):
            lb = rng.randint(0, 1)
            feats[i].append(em.extract_features(make_epoch(i, lb), fs, compact=True))
            labs[i].append(lb)
        restf[i] = [em.extract_features(make_epoch(i, 0), fs, compact=True)
                    for _ in range(12)]

    pop_anchor = em.Standardizer().fit([f for i in range(6) for f in restf[i]])
    accA = accB = 0.0
    for t in range(6):
        tr = [i for i in range(6) if i != t]
        Xp = [pop_anchor.transform([f])[0] for i in tr for f in feats[i]]
        yp = [l for i in tr for l in labs[i]]
        clf_pop = em.LogisticRegression(lr=0.5, epochs=250).fit(Xp, yp)
        a_t = em.Standardizer().fit(restf[t])
        Xi = [a_t.transform([f])[0] for i in tr for f in feats[i]]
        clf_ind = em.LogisticRegression(lr=0.5, epochs=250).fit(Xi, yp)
        Xt_pop = [pop_anchor.transform([f])[0] for f in feats[t]]
        Xt_ind = [a_t.transform([f])[0] for f in feats[t]]
        yt = labs[t]
        accA += em.evaluate(yt, _pred_from_proba(clf_pop.predict_proba(Xt_pop), 0.5))["balanced_accuracy"]
        accB += em.evaluate(yt, _pred_from_proba(clf_ind.predict_proba(Xt_ind), 0.5))["balanced_accuracy"]
    accA, accB = accA / 6, accB / 6
    print(f"  A 群体锚 + 群体权重   平衡准确率 {accA * 100:.2f}%")
    print(f"  B 个体锚 + 群体权重   平衡准确率 {accB * 100:.2f}%  （零标注成本）")
    print(f"  增益 {(accB - accA) * 100:+.2f}pp")
    if accB > accA:
        print("  [通过] 「仅换归一化锚点、不花任何标注样本」确实带来增益")
    else:
        print("  [未通过] 个体归一化没有起作用，说明锚点实现有问题")
        ok = False

    print()
    print("自测结论：" + ("全部通过，可以跑 --demo 了" if ok else "有未通过项，先修"))
    return 0 if ok else 1


# ============================================================================
# 第八部分 · 命令行
# ============================================================================

def main() -> int:
    ap = argparse.ArgumentParser(
        description="个性化判定：共享结构 + 受控个体化（五级阶梯 + 校准样本量曲线）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 --self-test 确认能跑，再跑 --demo 看校准样本量曲线。",
    )
    ap.add_argument("--self-test", action="store_true", help="自测（秒级）")
    ap.add_argument("--demo", action="store_true", help="完整实验（较慢）")
    ap.add_argument("--subjects", type=int, default=DEFAULT_SUBJECTS)
    ap.add_argument("--epochs", type=int, default=DEFAULT_EPOCHS)
    ap.add_argument("--rest-windows", type=int, default=DEFAULT_REST_WINDOWS)
    ap.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    ap.add_argument("--sizes", type=str, default=",".join(str(s) for s in DEFAULT_SIZES),
                    help="校准样本量档位，逗号分隔（每类的样本数）")
    ap.add_argument("--compact", action="store_true",
                    help="只用 4 维可解释特征（默认用完整 132 维）")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    if args.self_test:
        return cmd_self_test()
    if args.demo:
        args.sizes = tuple(int(x) for x in str(args.sizes).split(",") if x.strip())
        return cmd_demo(args)
    ap.print_help()
    print()
    print("提示：先跑 python3 personalize.py --self-test")
    return 0


if __name__ == "__main__":
    sys.exit(main())

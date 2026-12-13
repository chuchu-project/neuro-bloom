"""二维情绪判定：效价 × 唤醒度 —— 让「四种心情」各有来源。

============================================================
一句话结论
============================================================
从「一维」扩到「二维」，关键**不是**多训一个模型，
而是**用对的特征读对的维度**。

文献里这两件事的脑电机制是分开的：
    效价（愉悦↔不悦） → 前额 α 不对称（FAA）
    唤醒度（激动↔平静）→ 全局 β 功率 / β-(α+θ) 比
「Frontal alpha asymmetry (FAA) is among the most validated EEG markers
 of emotional valence」；「High arousal consistently elevates global beta
 and gamma power」，出处见文档末尾的引文表。

所以本模块的核心实验是一个 **2×2 交叉矩阵**：
    两个目标（效价 / 唤醒度）× 四个特征组（效价组 / 唤醒度组 / 对照 / 全特征）
如果机制真的是分开的，矩阵应该呈现出「匹配格高、不匹配格接近随机」的
清晰结构 —— 而且这是**客观可查**的，不靠嘴说。

============================================================
为什么要单独做「效价组 / 唤醒度组」这两组特征
============================================================
因为两种读法的**抗污染性**不同，这决定了它们能不能同时用：

    效价组用的全是**左右差值**（log α右 − log α左）。
    唤醒度对左右是同一因子，在差值里自动抵消 → 效价不会被唤醒度污染。

    唤醒度组用的是**全局量**（全体通道的 β 与 α 平均）。
    效价只动前额 8 个通道的 α，且左右方向相反、在全局平均里部分抵消
    → 唤醒度受效价影响较小（但仍有残留，本模块会实测这个残留有多少）。

============================================================
四象限：必须提前讲清的一件事 —— 乘法衰减
============================================================
把两个二分类拼成四象限，**象限准确率必然低于任一维**：

    若两维各自准确率 a、b，且彼此独立 → 四象限准确率 ≈ a × b

    例：两维各 85% → 象限上限约 72%

这不是 bug，是结构性的。文献里的实测也印证：
    跨被试+跨试次 LOSO：效价 88.13%，唤醒度 91.09%
    → 乘法期望约 80.3%，**实测四分类 67.66%**
    （Frontiers in Human Neuroscience, 2025）——实测比乘法还低，
    说明两维的误差是**正相关**的：同一个人两个维度都难读。

⚠️ 所以方案里写「四象限准确率」时必须同时写「单维准确率」与
   「乘法期望」三个数，否则那个数字无法解释。

============================================================
本模块刻意实现的一条防守基线
============================================================
MDPI Sensors 26(17):5327《Subject Identity Confounds qEEG Emotion
Recognition》报告：在 DEAP 上，
    同一批特征、同一个模型，epoch-pooled 评估 valence ROC-AUC 0.689 / arousal 0.711
    → 换成 participant-independent（真的换人）只剩 **0.493 / 0.447**
    → 而同样这些特征识别「这是哪个被试」，准确率高达 **0.998**
    → 一个**完全不用脑电**、只给每个 trial 赋该被试训练集正例率的预测器，
      就解释了 epoch-pooled 模型超出随机部分的 **42%~84%**

所以本模块内建 `prior_baseline`（不用脑电的基线）并同时输出
**普通准确率与平衡准确率**两个指标。那条基线会拿到很高的普通准确率、
但平衡准确率退回 50% —— 这正是「为什么对外必须报平衡准确率」的实证。

⚠️ 本模块用合成数据。合成数据只能证明「机制成立、代码路径通、对照设计有效」，
   不能当作效应量预测。真实数字必须接 DEAP / DREAMER 后用同一脚本重跑。
   尤其：合成数据里效价与唤醒度是**独立**抽取的，真实数据里两者相关，
   这会让象限准确率的乘法衰减规律变化 —— 真实数据上下面的结论要重算。

⚠️ 本模块只管**判定层**（脑电 → 二维情绪）。它不生成任何面向用户的文字 ——
   要给用户看，仍须走 state_lexicon.py 的封闭词表（四象限已在那里定义）。

用法：
    python3 emotion_map.py --self-test                     自测（秒级）
    python3 emotion_map.py --demo                          完整实验
    python3 emotion_map.py --demo --with-all               把 132 维全特征组也加进来（较慢）
    python3 emotion_map.py --demo --subjects 8 --epochs 80 换规模再跑
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import statistics
import sys

import band_calibrate as bc
import emotion_measure as em
import personalize as ps

# ============================================================================
# 第一部分 · 常数
# ============================================================================

# ---- 两个目标 ----
T_VALENCE = "valence"
T_AROUSAL = "arousal"
TARGETS = (T_VALENCE, T_AROUSAL)
TARGET_LABEL = {
    T_VALENCE: "效价（愉悦 ↔ 不悦）",
    T_AROUSAL: "唤醒度（激动 ↔ 平静）",
}
TARGET_FIELD = {T_VALENCE: "label", T_AROUSAL: "arousal"}

# ---- 四个特征组 ----
G_VALENCE = "feat_valence"
G_AROUSAL = "feat_arousal"
G_RANDOM = "feat_control"
G_ALL = "feat_all"
MATRIX_GROUPS = (G_VALENCE, G_AROUSAL, G_RANDOM)
GROUP_LABEL = {
    G_VALENCE: "效价组（前额 α 差值）",
    G_AROUSAL: "唤醒度组（全局 β / α）",
    G_RANDOM: "对照组（枕区 γ，与情绪无关）",
    G_ALL: "全特征组（132 维）",
}
GROUP_SHORT = {
    G_VALENCE: "效价组",
    G_AROUSAL: "唤醒组",
    G_RANDOM: "对照组",
    G_ALL: "全特征",
}

# 对照组挑 γ 通道：生成器里 γ 幅度是固定值、不受 label 与 arousal 影响，
# 所以它**唯一**的信息来源是每个人的个体增益（ch_offset）。
# 用它当对照组，能顺手暴露一件事：模型有多容易「靠认人」而不是「靠读情绪」。
CONTROL_KEYS = ("gamma_5", "gamma_11", "gamma_23")

# ---- 五级阶梯（沿用 personalize 的口径与常数）----
STRATEGIES = ps.STRATEGIES              # ("A","B","C","D","E")
STRATEGY_LABEL = dict(ps.STRATEGY_LABEL)
SHRINK_N0 = ps.SHRINK_N0

MODE_FIXED = ps.MODE_FIXED
MODE_INDIVIDUAL = ps.MODE_INDIVIDUAL
MODES = (MODE_FIXED, MODE_INDIVIDUAL)
MODE_LABEL = {MODE_FIXED: "固定频带", MODE_INDIVIDUAL: "个体化频带"}

# ---- 默认规模 ----
DEFAULT_SUBJECTS = 6
DEFAULT_EPOCHS = 60
DEFAULT_REST_WINDOWS = 24
DEFAULT_REPEATS = 4
DEFAULT_SIZES = (2, 4, 8)
REST_SECONDS = 40.0
MIN_TEST_PER_CLASS = 4
SUBJ_FIT_EPOCHS = 300
POP_FIT_EPOCHS = 300
POP_TRAIN_PER_SUBJECT = 30      # 群体模型每位训练被试最多取几段（纯 Python 下控开销）

# ---- 合成数据的个体差异范围（效价沿用 personalize 一组，唤醒度用文档建议范围）----
COUPLING_RANGE = ps.COUPLING_RANGE          # 效价 → 前额 α，(0.12, 0.60)
NOISE_RANGE = ps.NOISE_RANGE                # 背景噪声，(1.0, 2.6)
AROUSAL_BETA_RANGE = (-0.60, 1.80)          # 唤醒度 → β 增益（允许为负 = 方向相反）
AROUSAL_ALPHA_RANGE = (-1.20, 2.50)         # 唤醒度 → α 抑制增益（允许为负）

# ---- 四象限（词表与 state_lexicon 的四象限一致；此处只用于报表，不出界面）----
QUADRANTS = (
    (1, 0, "平静"),
    (1, 1, "有活力"),
    (0, 0, "低落"),
    (0, 1, "紧张"),
)
QUAD_NAME = {(v, a): name for v, a, name in QUADRANTS}
QUAD_ORDER = [(v, a) for v, a, _ in QUADRANTS]
QUAD_LABEL = {(v, a): f"{name}（效价{'高' if v else '低'}·唤醒{'高' if a else '低'}）"
              for v, a, name in QUADRANTS}


# ============================================================================
# 第二部分 · 特征区块：一次算完，按机制分组取子集
# ============================================================================

# 前额左右配对（用不同的电极对算 FAA，多算几个版本是为了让"效价组"有 3 维、
# 与"唤醒度组"维度对齐，对照才公平）
FAA_PAIRS = (
    ("faa_f8f7", 20, 3),     # F8 − F7
    ("faa_fp2fp1", 16, 0),   # Fp2 − Fp1
)


def extract_blocks(epoch: list[list[float]], fs: float,
                   bands: dict[str, tuple[float, float]] | None = None
                   ) -> dict[str, float]:
    """把一段多通道信号变成**带名字**的特征字典。

    与 em.extract_features 的关系：
      前 132 个键（theta_0..31 / alpha_0..31 / beta_0..31 / gamma_0..31 +
      alpha_occ / faa / beta_minus_alpha / theta_minus_beta）
      **逐位等于** em.extract_features(compact=False) 的输出。
      这不是巧合 —— 计算过程直接复用 emotion_measure 的
      band_powers_multi 与 log_power，所以数值必然一致（自测①锁死这条）。

      之后的键是额外的派生量，只供"按机制分组"使用，不进 132 维。
    """
    bands = bands if bands is not None else em.BANDS
    n_ch = len(epoch)

    band_logs: dict[str, list[float]] = {}
    for band, (lo, hi) in bands.items():
        targets = em._band_targets(lo, hi)
        row: list[float] = []
        for ch in range(n_ch):
            psd = em.band_powers_multi(epoch[ch], fs, targets)
            row.append(em.log_power(sum(psd.values()) / len(psd)))
        band_logs[band] = row

    def _mean(xs: list[float], idx: list[int]) -> float:
        vals = [xs[i] for i in idx if i < len(xs)]
        return sum(vals) / len(vals) if vals else 0.0

    a_occ = _mean(band_logs["alpha"], em.OCCIPITAL)
    b_occ = _mean(band_logs["beta"], em.OCCIPITAL)
    t_occ = _mean(band_logs["theta"], em.OCCIPITAL)

    b: dict[str, float] = {}
    for band in bands:
        for i, v in enumerate(band_logs[band]):
            b[f"{band}_{i}"] = v
    # ---- 以下 4 个与 em.extract_features 的派生量顺序、定义完全一致 ----
    b["alpha_occ"] = a_occ
    b["faa"] = band_logs["alpha"][em.FAA_RIGHT] - band_logs["alpha"][em.FAA_LEFT]
    b["beta_minus_alpha"] = b_occ - a_occ
    b["theta_minus_beta"] = t_occ - b_occ

    # ---- 以下为分组用的额外派生量（不进 132 维）----
    for name, ri, li in FAA_PAIRS:
        b[name] = band_logs["alpha"][ri] - band_logs["alpha"][li]
    b["alpha_ant_L"] = _mean(band_logs["alpha"], em.FRONTAL_LEFT)
    b["alpha_ant_R"] = _mean(band_logs["alpha"], em.FRONTAL_RIGHT)
    b["faa_ant"] = b["alpha_ant_R"] - b["alpha_ant_L"]
    b["alpha_all"] = statistics.fmean(band_logs["alpha"])
    b["beta_all"] = statistics.fmean(band_logs["beta"])

    return b


def base_132_keys(bands: dict[str, tuple[float, float]]) -> list[str]:
    """132 维全特征的键顺序，与 em.extract_features(compact=False) 完全对齐。"""
    keys: list[str] = []
    for band in bands:
        keys.extend(f"{band}_{i}" for i in range(len(em.DEAP_CHANNELS)))
    keys.extend(["alpha_occ", "faa", "beta_minus_alpha", "theta_minus_beta"])
    return keys


def group_keys(group: str, bands: dict[str, tuple[float, float]]) -> list[str]:
    """每组用哪些键。

    三组都刻意做成 3 维 —— 维度不同会让"准确率差异"混进"模型容量差异"，
    对照就不干净了。
    """
    if group == G_VALENCE:
        # 全是左右差值 → 对全局幅度变化免疫，唤醒度污染不进来
        return ["faa", "faa_f8f7", "faa_fp2fp1"]
    if group == G_AROUSAL:
        # 全是全局量 → 唤醒度的直接表现
        return ["beta_all", "alpha_all", "beta_minus_alpha"]
    if group == G_RANDOM:
        return list(CONTROL_KEYS)
    if group == G_ALL:
        return base_132_keys(bands)
    raise ValueError(f"未知特征组：{group!r}")


def vec(blocks: dict[str, float], keys: list[str]) -> list[float]:
    return [blocks[k] for k in keys]


# ============================================================================
# 第三部分 · 锚点（个体归一化）与模型
# ============================================================================

Anchor = dict[str, tuple[float, float]]


def fit_anchor(block_list: list[dict[str, float]]) -> Anchor:
    """在一批 blocks 上拟合逐维 z-score 统计量。

    用 dict 而不是定长向量，是因为后面要按特征组取子集 ——
    锚点在全键上拟合一次，各组共用，取子集时按名字取，不会串位。
    （若用列表 + 位置索引，换个特征组就会静默取错列。）
    """
    if not block_list:
        return {}
    keys = list(block_list[0].keys())
    out: Anchor = {}
    for k in keys:
        vals = [d[k] for d in block_list]
        m = statistics.fmean(vals)
        s = statistics.pstdev(vals)
        out[k] = (m, max(s, 1e-9))
    return out


def apply_anchor(blocks: dict[str, float], anchor: Anchor,
                 keys: list[str]) -> list[float]:
    out: list[float] = []
    for k in keys:
        m, s = anchor[k]
        out.append((blocks[k] - m) / s)
    return out


def fit_model(X: list[list[float]], y: list[int],
              epochs: int = SUBJ_FIT_EPOCHS) -> em.LogisticRegression:
    return em.LogisticRegression(lr=0.5, epochs=epochs, l2=0.01).fit(X, y)


def predict_with(w: list[float], b: float, X: list[list[float]],
                 thr: float) -> list[int]:
    zs = [b + sum(wj * xj for wj, xj in zip(w, x)) for x in X]
    return [1 if em.sigmoid(z) >= thr else 0 for z in zs]


def proba_with(w: list[float], b: float, X: list[list[float]]) -> list[float]:
    return [em.sigmoid(b + sum(wj * xj for wj, xj in zip(w, x))) for x in X]


# ============================================================================
# 第四部分 · 不用脑电的基线（这是本模块最重要的防守）
# ============================================================================

def prior_baseline(y_train: list[int], n_test: int,
                   rng: random.Random) -> list[int]:
    """不用脑电：按训练集正例率给每个测试样本随机猜一个标签。

    为什么必须有这条基线：
      MDPI Sensors 26(17):5327 用一个同样不需要脑电的预测器（给每个 trial
      赋该被试训练集的正例率），解释了 epoch-pooled 模型超出随机部分的
      42%~84%。也就是说，那种"高准确率"里有一大半根本不是读出来的情绪，
      而是"猜中了这个人的答案分布"。

    这条基线的两个数字会形成对照：
      普通准确率 → 会接近"多数类比例"，看着不低
      平衡准确率 → 退回 50%，原形毕露
    """
    p = (sum(y_train) / len(y_train)) if y_train else 0.5
    return [1 if rng.random() < p else 0 for _ in range(n_test)]


# ============================================================================
# 第四部分之二 · 真实数据集（DEAP）的读入
# ============================================================================

# 真值从哪来：DEAP 的 .dat 自带的 labels 里，效价与唤醒度被「关于中性点折叠」过
# （每行要么等于官方值、要么等于 9 − 官方值，正负方向被抹掉）。
# 所以标签一律读官方自评表 Metadata/participant_ratings.xls，
# 由 deap_prepare.py 写进特征表的 valence_raw / arousal_raw 两列。
LABEL_MEDIAN = "median"
LABEL_FIXED = "fixed"
LABEL_SCHEMES = (LABEL_MEDIAN, LABEL_FIXED)


def _median_split(values: list[float]) -> list[int]:
    """按被试自己的中位数二分。返回与 values 等长的 0/1 列表。

    为什么用个体中位数而不是文献里常见的固定 5 分：
      ① 文献（MDPI Sensors 26(17):5327 引用的那组结果）报道固定 5 分阈值
         只对 6%~16% 的被试最优 —— 它在替少数人做决定；
      ② DEAP 的评分分布明显偏负（valence 中位数 3.08），固定 5 分会把
         多数人判成「无正样本」，本数据上会导致大量被试整段被丢弃；
      ③ 这正是本项目 C 档「阈值按人校准」的做法，用真实数据顺带把它落实了。

    代价必须写清楚：中位数二分**人为造出 20/20 的类别平衡**，
    于是「不用脑电的基线」在这套切分下恒为 50%（普通准确率与平衡准确率重合）。
    第 4 张表的基线防守在这条路径上**不成立**，防守要靠跨被试对照，
    不能靠类别不平衡。这一条已写进 caveats()。
    """
    s = sorted(values)
    n = len(s)
    if n == 0:
        return []
    med = s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])
    return [1 if v > med else 0 for v in values]


def load_deap_dataset(csv_path: str, meta_path: str | None,
                      label_scheme: str, keep_keys: list[str],
                      rest_max: int, verbose: bool = True) -> dict:
    """读 deap_prepare.py 产出的特征表，变成 run_experiment 认识的结构。

    返回
        records     每个任务窗一条 dict，含 subject / label / arousal / blocks / trial
        rest_blocks {被试: [静息窗的 blocks, ...]}
        trial_group 每个任务窗所属的「试次」标识
        diag        每个被试的 PAF 与来源（estimated / fallback）

    为什么要显式带上「试次」这一层：
      DEAP 的标签是**试次级**的 —— 一个 60 秒试次里的所有窗共享同一个自评。
      如果按窗随机切分，同一个试次的一部分窗进校准集、另一部分进测试集，
      模型等于在测试集上见过答案。这条捷径能让准确率凭空涨十几个百分点，
      而且**不会报错**。所以切分必须按试次整组进行（见 _split_pool）。
    """
    if meta_path is None:
        meta_path = os.path.splitext(csv_path)[0] + "_meta.json"
    meta: dict = {}
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)

    with open(csv_path, encoding="utf-8", newline="") as fh:
        rd = csv.reader(fh)
        header = next(rd)
        pos = {name: k for k, name in enumerate(header)}
        feat_idx = [(k, pos[k]) for k in keep_keys if k in pos]
        missing = [k for k in keep_keys if k not in pos]
        if missing:
            raise SystemExit(f"特征表里缺少这些列：{missing}\n"
                             f"（可用列：{sorted(set(pos) - {'subject','kind','trial','exp_id','valence_raw','arousal_raw'})}）")
        i_sub, i_kind = pos["subject"], pos["kind"]
        i_trial = pos["trial"]
        i_v, i_a = pos["valence_raw"], pos["arousal_raw"]

        raw_task: dict[str, list] = {}
        raw_rest: dict[str, list] = {}
        for row in rd:
            if not row:
                continue
            sub = row[i_sub]
            blocks = {k: float(row[j]) for k, j in feat_idx}
            rec = (row[i_trial], float(row[i_v]), float(row[i_a]), blocks)
            (raw_rest if row[i_kind] == "rest" else raw_task).setdefault(
                sub, []).append(rec)

    subj_ids = sorted(raw_task)
    if not subj_ids:
        raise SystemExit("特征表里没有任务窗（kind=task）")

    records: list[dict] = []
    trial_group: list[str] = []
    rest_blocks: dict[str, list[dict]] = {}
    meta_subj = meta.get("subjects", {})

    for sub in subj_ids:
        recs = raw_task[sub]
        # 标签按**试次**取，不是按窗取（同试次的窗本来就只有同一个自评）
        per_trial: dict[str, tuple[float, float]] = {}
        for t, v, a, _ in recs:
            per_trial[str(t)] = (v, a)
        order = sorted(per_trial, key=lambda x: int(x))
        if label_scheme == LABEL_MEDIAN:
            yv = dict(zip(order, _median_split([per_trial[t][0] for t in order])))
            ya = dict(zip(order, _median_split([per_trial[t][1] for t in order])))
        elif label_scheme == LABEL_FIXED:
            yv = {t: int(per_trial[t][0] >= 5.0) for t in order}
            ya = {t: int(per_trial[t][1] >= 5.0) for t in order}
        else:
            raise ValueError(f"未知标注方案：{label_scheme!r}")

        for t, v, a, blocks in recs:
            t = str(t)
            records.append({"subject": sub, "trial": int(t),
                            "label": yv[t], "arousal": ya[t],
                            "rating_valence": v, "rating_arousal": a,
                            "blocks": blocks})
            trial_group.append(f"{sub}#{t}")

        rb = raw_rest.get(sub, [])
        rest_blocks[sub] = [item[3] for item in rb][:rest_max]

    diag = {}
    for sub in subj_ids:
        m = meta_subj.get(sub, {})
        diag[sub] = {"paf": m.get("paf_used", float("nan")),
                     "paf_source": m.get("paf_source", "unknown"),
                     "paf_reliable": m.get("paf_reliable", None)}

    n_fallback = sum(1 for m in meta_subj.values()
                     if m.get("paf_source") == "fallback")
    n_est = sum(1 for m in meta_subj.values()
                if m.get("paf_source") == "estimated")
    n_rest = sum(len(v) for v in rest_blocks.values())

    if verbose:
        print(f"  已读入 DEAP 特征表：{csv_path}")
        print(f"    {len(subj_ids)} 位被试，任务窗 {len(records)}，"
              f"静息窗 {n_rest}，特征 {len(feat_idx)} 维")
        print(f"    标注方案：{label_scheme}"
              f"（{'按被试自身中位数二分' if label_scheme == LABEL_MEDIAN else '固定 5 分'}）")
        print(f"    个体化频带：估计成功 {n_est} 位，"
              f"因 α 峰不可辨识回退固定频带 {n_fallback} 位")
        if meta.get("label_source"):
            print(f"    标签来源：{meta['label_source']}")
        print()

    return {"records": records, "rest_blocks": rest_blocks,
            "trial_group": trial_group, "subj_ids": subj_ids,
            "diag": diag, "meta": meta,
            "n_fallback": n_fallback, "n_estimated": n_est,
            "label_scheme": label_scheme}


# ============================================================================
# 第五部分 · 主实验
# ============================================================================

def _split_pool(rows_by_subject: dict[str, list[int]],
                n_per_class: int, rng: random.Random
                ) -> dict[str, tuple[list[int], list[int]]]:
    """给每位被试切出（校准集索引, 测试集索引），两者严格不重叠。

    按**效价**分层切（每类正好 n 个），两路共用同一批索引 ——
    这样四象限的配对分析才有意义（同一批样本、同一时刻上的两维判定）。
    代价是唤醒度的类别比例不被控制，由数据自然决定；
    这不影响结论，因为评估用的是**平衡准确率**，它天生抗类别不平衡。

    ------------------------------------------------------------------
    切分单位是「整组」，不是「单行」。这是接真实数据时加的一层防护。
    ------------------------------------------------------------------
    合成数据里每一段 epoch 自带一个连续标签，一行为一组，所以这一步是透明的。
    但 DEAP 的标签是**试次级**的：一个 60 秒试次切出的所有窗共享同一个自评。
    若按窗随机切，同一个试次会同时出现在校准集和测试集里 ——
    模型在测试集上见过答案，准确率凭空虚高十几个百分点，而且**不报错**。
    所以行的分组必须整体进同一侧。

    对合成数据这条改动是**逐位无副作用**的：每组只有一行时，
    洗牌的对象长度不变、随机数消耗次序不变、取前 n 个的结果也不变
    （已用默认输出指纹锁死，见文件头的复现说明）。
    """
    out: dict[str, tuple[list[int], list[int]]] = {}
    for s, rows in rows_by_subject.items():
        pos = [i for i in rows if _LABELS[s][i] == 1]
        neg = [i for i in rows if _LABELS[s][i] == 0]

        def groupify(idxs: list[int]) -> tuple[dict[str, list[int]], list[str]]:
            g: dict[str, list[int]] = {}
            for i in idxs:
                g.setdefault(_GROUPS[s].get(i, f"row{i}"), []).append(i)
            keys = list(g)
            rng.shuffle(keys)               # 与旧实现消耗同样的随机数
            return g, keys

        def take(g: dict[str, list[int]], keys: list[str],
                 n: int) -> tuple[list[int], list[int]]:
            """按整组取：取 **n 个组**，其余留作测试集。

            n 的单位是「组」，而组 = 一个标注单元。
            这样 n 才真正等于方案里写的「向用户要几次自评」。

            为什么不能写成「累计样本数到 n 就停」：
              合成数据里每段 epoch 自带独立自评，一行为一组，
              「取 n 组」与「取 n 个样本」等价（对合成路径逐位无副作用）。
              但真实数据的标注是**试次级** —— DEAP 一个 60 秒试次切出 6 个窗，
              这 6 个窗共享同一个自评。若按样本数凑够 n 就停，
              n=2 和 n=4 都会只拿到 1 个试次（6 ≥ 4），
              于是「每类 2 / 4 / 8 个标注样本」整条横轴退化成 1 / 1 / 2 个试次，
              阶梯表看起来有三级、实际上只有两个点，而且每级的标题是假的。
              这个错误不会报错、不会崩，只会让样本量-准确率曲线变成一条平线。
            """
            picked: list[int] = []
            rest: list[int] = []
            for i, k in enumerate(keys):
                (picked if i < n else rest).extend(g[k])
            return picked, rest

        g_pos, k_pos = groupify(pos)
        g_neg, k_neg = groupify(neg)
        cal_pos, test_pos = take(g_pos, k_pos, n_per_class)
        cal_neg, test_neg = take(g_neg, k_neg, n_per_class)

        if (len(test_pos) < MIN_TEST_PER_CLASS
                or len(test_neg) < MIN_TEST_PER_CLASS):
            continue
        cal = cal_pos + cal_neg
        test = test_pos + test_neg
        rng.shuffle(cal)
        out[s] = (cal, test)
    return out


# 切分辅助用的全局表（在 run_experiment 里填），避免把标签层层传参
_LABELS: dict[str, dict[int, int]] = {}
_GROUPS: dict[str, dict[int, str]] = {}


def run_experiment(subjects: int, epochs: int, rest_windows: int,
                   sizes: tuple[int, ...], repeats: int,
                   with_all: bool, seed: int, verbose: bool = True,
                   source: str = "synthetic", blocks_csv: str | None = None,
                   blocks_meta: str | None = None,
                   label_scheme: str = LABEL_MEDIAN) -> dict:
    """两目标 × 多特征组 × 两种频带模式，全部共享同一批切分。

    source="synthetic"（默认）走合成数据，行为与本函数加入真实数据支持之前
    **逐位相同**；source="deap" 走 deap_prepare.py 产出的真实特征表。
    两条路径在下面这一段之后完全合流 —— 切分、锚点、五级阶梯、报表全部共用，
    所以「合成 vs 真实」的对比是同一个算法换数据，而不是两套算法。
    """

    fs, dur = em.DEFAULT_FS, em.DEFAULT_DUR
    groups = list(MATRIX_GROUPS) + ([G_ALL] if with_all else [])

    precomputed = (source == "deap")
    deap = None
    if precomputed:
        # 真实数据的特征已在离线阶段按**个体化频带**算好，键名与频带取值无关，
        # 所以这里只需要在「个体化频带」这一种模式下跑 —— 也正是全部报表用的模式。
        keep_keys: list[str] = []
        for g in groups:
            for k in group_keys(g, em.BANDS):
                if k not in keep_keys:
                    keep_keys.append(k)
        deap = load_deap_dataset(blocks_csv, blocks_meta, label_scheme,
                                 keep_keys, rest_windows, verbose=verbose)
        records = deap["records"]
        rest_blocks_pre = deap["rest_blocks"]
        trial_group = deap["trial_group"]
        subj_ids = deap["subj_ids"]
        rest_by_subject = None
    else:
        if verbose:
            print("  正在合成数据（每人 PAF、效价耦合、唤醒度两条通路都独立随机）……")
        records, rest, truth = bc.synth_with_paf(
            n_subjects=subjects, n_epochs=epochs, fs=fs, dur=dur,
            seed=seed, compact=True, rest_seconds=REST_SECONDS,
            coupling_lo=COUPLING_RANGE[0], coupling_hi=COUPLING_RANGE[1],
            noise_lo=NOISE_RANGE[0], noise_hi=NOISE_RANGE[1],
            arousal_beta_lo=AROUSAL_BETA_RANGE[0], arousal_beta_hi=AROUSAL_BETA_RANGE[1],
            arousal_alpha_lo=AROUSAL_ALPHA_RANGE[0], arousal_alpha_hi=AROUSAL_ALPHA_RANGE[1],
        )
        subj_ids = sorted({r["subject"] for r in records})
        rest_by_subject = {r["subject"]: r["epoch"] for r in rest}
        rest_blocks_pre = None
        trial_group = [f"row{i}" for i in range(len(records))]

    # 每位被试的标注池索引 + 标签表 + 分组表
    rows_by_subject: dict[str, list[int]] = {s: [] for s in subj_ids}
    for i, r in enumerate(records):
        rows_by_subject[r["subject"]].append(i)
    _LABELS.clear()
    _LABELS.update({s: {} for s in subj_ids})
    _GROUPS.clear()
    _GROUPS.update({s: {} for s in subj_ids})
    for i, r in enumerate(records):
        _LABELS[r["subject"]][i] = r["label"]
        _GROUPS[r["subject"]][i] = trial_group[i]

    # 结果容器
    #   results[mode][group][target][size][strategy] = {"bal": [...], "acc": [...], "pair": [...]}
    results: dict = {m: {g: {t: {n: {s: {"bal": [], "acc": [], "cal": [],
                                         "pair": [], "subj": []}
                                     for s in STRATEGIES}
                              for n in sizes}
                         for t in TARGETS}
                     for g in groups}
                for m in MODES}
    diag: dict = {}

    for mode in (MODES if not precomputed else (MODE_INDIVIDUAL,)):
        bands_of: dict[str, dict[str, tuple[float, float]]] = {}
        paf_info: dict[str, dict] = {}
        if precomputed:
            # 频带已在离线阶段用个体 PAF 定好；这里只是留痕供报表用
            paf_info = dict(deap["diag"])
            bands_of = {s: dict(em.BANDS) for s in subj_ids}
            blocks_by_row = [r["blocks"] for r in records]
            rest_win_blocks = rest_blocks_pre
            if verbose:
                print(f"  [{MODE_LABEL[mode]}] 使用离线预计算特征"
                      f"（{len(records)} 段任务 + "
                      f"{sum(len(v) for v in rest_win_blocks.values())} 段静息）……")
        else:
            fixed_mode = (mode == MODE_FIXED)
            for s in subj_ids:
                if fixed_mode:
                    bands_of[s] = dict(em.BANDS)
                    paf_info[s] = {"paf_used": 10.5}
                else:
                    e = bc.estimate_paf(rest_by_subject[s], fs)
                    paf = e["paf"] if e.get("paf") is not None else 10.5
                    e["paf_used"] = paf
                    paf_info[s] = e
                    bands_of[s] = bc.individual_bands(paf)

            # ---- 每段 epoch 的 blocks（只算一次，两组频带模式各算一遍）----
            if verbose:
                print(f"  [{MODE_LABEL[mode]}] 提取 {len(records)} 段特征（含静息窗）……")
            blocks_by_row: list[dict[str, float]] = []
            for r in records:
                blocks_by_row.append(extract_blocks(r["epoch"], fs, bands_of[r["subject"]]))

            # 静息窗（与任务段等长）→ blocks
            rest_win_blocks = {}
            for s in subj_ids:
                wins = ps.split_rest_windows(rest_by_subject[s], fs, dur, rest_windows)
                rest_win_blocks[s] = [extract_blocks(w, fs, bands_of[s]) for w in wins]

        # ---- 每位被试的个体锚点（零标注，只用静息）----
        anchors: dict[str, Anchor] = {
            s: fit_anchor(rest_win_blocks[s]) for s in subj_ids
        }

        # ---- 群体锚点：对每个 target 都是"其余被试的静息窗汇总"----
        pop_anchor: dict[str, Anchor] = {}
        for target in subj_ids:
            pool: list[dict[str, float]] = []
            for s in subj_ids:
                if s != target:
                    pool.extend(rest_win_blocks[s])
            pop_anchor[target] = fit_anchor(pool)

        # ---- 群体模型权重：两种锚空间各训一次，按（组, target）缓存 ----
        #   这里刻意缓存：五级阶梯里 A 与 B/C 共用同一个群体模型，
        #   不缓存的话会把同一件事重复算 3 遍（纯 Python 下代价很明显）。
        pop_model: dict = {}

        for group in groups:
            # 键名与频带的取值无关（两套频带模式下键名相同），取一次即可
            key_names = group_keys(group, em.BANDS)
            for target in subj_ids:
                tr_rows = [i for s in subj_ids if s != target
                           for i in rows_by_subject[s]]
                # 控开销：每位训练被试最多取 POP_TRAIN_PER_SUBJECT 段
                tr_rows = _cap_per_subject(tr_rows, records)

                # 两种锚空间下的训练矩阵。与目标标签无关，故只算一次、两目标共用。
                #   PX：群体锚空间（A 用）
                #   IX：训练被试各自的个体锚空间（B/C 用）——
                #       模拟"群体模型曾在自己归一化过的数据上训练"。
                PX = [apply_anchor(blocks_by_row[i], pop_anchor[target], key_names)
                      for i in tr_rows]
                IX = [apply_anchor(blocks_by_row[i],
                                   anchors[records[i]["subject"]], key_names)
                      for i in tr_rows]
                for tgt in TARGETS:
                    ytr = [records[i][TARGET_FIELD[tgt]] for i in tr_rows]
                    pop_model[(group, target, tgt, "pop")] = fit_model(
                        PX, ytr, epochs=POP_FIT_EPOCHS)
                    pop_model[(group, target, tgt, "ind")] = fit_model(
                        IX, ytr, epochs=POP_FIT_EPOCHS)

        # ---- 逐档位、逐重复跑 ----
        for n in sizes:
            for rep in range(repeats):
                rng = random.Random(seed * 7919 + n * 131 + rep)
                splits = _split_pool(rows_by_subject, n, rng)
                if not splits:
                    continue
                for target in subj_ids:
                    if target not in splits:
                        continue
                    cal_idx, test_idx = splits[target]
                    for group in groups:
                        subj_keys = group_keys(group, bands_of[target])
                        # 校准集与测试集都用在**这个人自己的锚点**上
                        CAL = [apply_anchor(blocks_by_row[i], anchors[target], subj_keys)
                               for i in cal_idx]
                        TEST = [apply_anchor(blocks_by_row[i], anchors[target], subj_keys)
                                for i in test_idx]
                        CAL_POP = [apply_anchor(blocks_by_row[i], pop_anchor[target],
                                                subj_keys) for i in cal_idx]
                        TEST_POP = [apply_anchor(blocks_by_row[i], pop_anchor[target],
                                                 subj_keys) for i in test_idx]

                        for tgt in TARGETS:
                            col = TARGET_FIELD[tgt]
                            y_cal = [records[i][col] for i in cal_idx]
                            y_test = [records[i][col] for i in test_idx]
                            if len(set(y_cal)) < 2:
                                continue

                            gm_pop = pop_model[(group, target, tgt, "pop")]
                            gm_ind = pop_model[(group, target, tgt, "ind")]

                            # ---- A：群体锚 + 群体权重 ----
                            pred_A = predict_with(gm_pop.w, gm_pop.b, TEST_POP, 0.5)
                            # ---- B：个体锚 + 群体权重，阈值 0.5 ----
                            pred_B = predict_with(gm_ind.w, gm_ind.b, TEST, 0.5)
                            # ---- C：B + 个体分位数阈值 ----
                            pr_cal = proba_with(gm_ind.w, gm_ind.b, CAL)
                            thr_c = ps.prior_matching_threshold(pr_cal, y_cal)
                            pred_C = predict_with(gm_ind.w, gm_ind.b, TEST, thr_c)
                            # ---- D：个体锚 + 个体权重（全量拟合）----
                            own = fit_model(CAL, y_cal, epochs=SUBJ_FIT_EPOCHS)
                            pred_D = predict_with(own.w, own.b, TEST, 0.5)
                            # ---- E：D 的权重向群体收缩 ----
                            kappa = ps.shrink_weight(len(cal_idx), SHRINK_N0)
                            w_e, b_e = ps.blend_weights(gm_ind.w, gm_ind.b,
                                                        own.w, own.b, kappa)
                            pred_E = predict_with(w_e, b_e, TEST, 0.5)

                            for tag_s, pred in (("A", pred_A), ("B", pred_B),
                                                ("C", pred_C), ("D", pred_D),
                                                ("E", pred_E)):
                                r = em.evaluate(y_test, pred)
                                slot = results[mode][group][tgt][n][tag_s]
                                slot["bal"].append(r["balanced_accuracy"])
                                slot["acc"].append(r["accuracy"])
                                slot["cal"].append(y_cal)
                                slot["pair"].append((y_test, pred))
                                slot["subj"].append(target)

        if precomputed:
            diag[mode] = {
                "paf": {s: paf_info[s].get("paf") for s in subj_ids},
                "paf_source": {s: paf_info[s].get("paf_source", "?")
                               for s in subj_ids},
                "arousal_ka": {}, "arousal_kb": {}, "coupling": {},
            }
        else:
            diag[mode] = {
                "paf": {s: paf_info[s].get("paf_used") for s in subj_ids},
                "paf_source": {s: "estimated" for s in subj_ids},
                "arousal_ka": {s: next(r["arousal_ka"] for r in records
                                       if r["subject"] == s) for s in subj_ids},
                "arousal_kb": {s: next(r["arousal_kb"] for r in records
                                       if r["subject"] == s) for s in subj_ids},
                "coupling": {s: next(r["coupling"] for r in records
                                     if r["subject"] == s) for s in subj_ids},
            }

    return {
        "results": results,
        "sizes": tuple(sizes),
        "groups": tuple(groups),
        "subjects": len(subj_ids),
        "epochs": epochs,
        "repeats": repeats,
        "diag": diag,
        "source": source,
        "deap": deap,
    }


def _cap_per_subject(rows: list[int], records: list[dict]) -> list[int]:
    """每位训练被试最多取 POP_TRAIN_PER_SUBJECT 段，控住群体模型的拟合开销。"""
    per: dict[str, int] = {}
    out: list[int] = []
    for i in rows:
        s = records[i]["subject"]
        if per.get(s, 0) < POP_TRAIN_PER_SUBJECT:
            per[s] = per.get(s, 0) + 1
            out.append(i)
    return out


# ============================================================================
# 第六部分 · 报表
# ============================================================================

def _m(xs: list[float]) -> float:
    return statistics.fmean(xs) if xs else float("nan")


def _ok(v: float) -> bool:
    return v == v


def table_matrix(res: dict, strategy: str = "E") -> dict:
    """第 1 张表：2 目标 × 4 特征组的交叉矩阵 —— 本模块最核心的一张表。

    ⚠ 这张表的口径是**样本量档位里最大的那一档**（res["sizes"][-1]），
    而不是命令行 --at 指定的横截面档位。两者默认并不相同
    （--at 默认 4，最大档位默认 8）。

    这个差别以前只存在于代码里、没写在报表上，后果很具体：
    读者会拿「第 1 张表的 8 个标注样本」去和「第 2 张表的 4 个标注样本」
    并排比较，以为口径一致；而这两张表恰恰是答辩时被要求互相印证的一对。
    只要 --sizes 一改，第 1 张表就会跟着变、其余四张不变，
    看起来像"结果不稳定"，实际是口径没对齐。

    为什么这里取最大档位：交叉矩阵要立的是「两个维度用的是两套可分离的
    脑电机制」这一**结构性**事实，估计越稳越好；第 2~5 张表要回答的是
    「个体化要花几次标注」这一**成本**问题，必须在同一个横截面上比。
    两个目的不同，档位可以不同，但**必须写出来**。
    """
    sizes = res["sizes"]
    n = sizes[-1]
    print("=" * 84)
    print(f"第 1 张表 · 交叉矩阵：用【哪组特征】读【哪个维度】"
          f"（策略 {strategy}，个体化频带，每类 {n} 个标注样本）")
    print("=" * 84)
    groups = res["groups"]
    hdr = f"  {'目标':<22}" + "".join(f"{GROUP_SHORT[g]:>12}" for g in groups)
    print(hdr)
    print("  " + "-" * (22 + 12 * len(groups)))
    cell: dict = {}
    for tgt in TARGETS:
        row = f"  {TARGET_LABEL[tgt]:<22}"
        for g in groups:
            v = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n][strategy]["bal"])
            cell[(tgt, g)] = v
            row += f"{v * 100:>11.2f}%" if _ok(v) else f"{'—':>12}"
        print(row)
    print("  " + "-" * (22 + 12 * len(groups)))
    print()
    # 匹配 vs 不匹配
    print("  对角 vs 非对角（同一目标下，匹配特征组 − 不匹配特征组）：")
    for tgt, match_g, mism_g in ((T_VALENCE, G_VALENCE, G_AROUSAL),
                                 (T_AROUSAL, G_AROUSAL, G_VALENCE)):
        a, b = cell[(tgt, match_g)], cell[(tgt, mism_g)]
        if _ok(a) and _ok(b):
            print(f"    {TARGET_LABEL[tgt]:<22} 匹配 {a * 100:6.2f}%  −  "
                  f"不匹配 {b * 100:6.2f}%  =  {(a - b) * 100:+6.2f}pp")
    print()
    print("  读这张表：")
    print("    · 对角线（效价×效价组、唤醒度×唤醒度组）应当显著高于非对角线。")
    print("      若成立，说明两个维度用的是两套可分离的脑电机制 —— 这是客观证据。")
    print("    · 非对角线若接近 50%，说明「用错特征读某个维度」等于随机猜。")
    print("    · 对照组的绝对值就是「这套流程能凭空造出多少准确率」的下限。")
    print("      它高 = 模型在靠认人而不是靠读情绪（见第 4 张表）。")
    print()
    return cell


def table_ladder(res: dict, at_n: int) -> None:
    """第 2 张表：在各自的匹配特征组下，两目标的五级阶梯并排。"""
    sizes = res["sizes"]
    n = at_n if at_n in sizes else min(sizes, key=lambda s: abs(s - at_n))
    print("=" * 84)
    print(f"第 2 张表 · 五级阶梯（每类 {n} 个标注样本，个体化频带，各自用匹配特征组）")
    print("=" * 84)
    print(f"  {'级别':<30}{'效价':>13}{'唤醒度':>13}")
    print("  " + "-" * 56)
    for s in STRATEGIES:
        row = f"  {STRATEGY_LABEL[s]:<30}"
        for tgt, g in ((T_VALENCE, G_VALENCE), (T_AROUSAL, G_AROUSAL)):
            v = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n][s]["bal"])
            row += f"{v * 100:>12.2f}%" if _ok(v) else f"{'—':>13}"
        print(row)
    print("  " + "-" * 56)
    for tgt, g in ((T_VALENCE, G_VALENCE), (T_AROUSAL, G_AROUSAL)):
        base = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n]["A"]["bal"])
        b_ = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n]["B"]["bal"])
        e_ = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n]["E"]["bal"])
        print(f"  {TARGET_LABEL[tgt]:<30} 免费档(B−A) {(b_ - base) * 100:+6.2f}pp"
              f"   收缩档(E−B) {(e_ - b_) * 100:+6.2f}pp")
    print()
    print("  一个必须先看的判据：群体模型本身还有效吗？")
    for tgt, g in ((T_VALENCE, G_VALENCE), (T_AROUSAL, G_AROUSAL)):
        a_ = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n]["A"]["bal"])
        d_ = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n]["D"]["bal"])
        e_ = _m(res["results"][MODE_INDIVIDUAL][g][tgt][n]["E"]["bal"])
        verdict = "有效" if a_ > 0.55 else "接近随机 → 已失效"
        print(f"    {TARGET_LABEL[tgt]:<24} A 档 {a_ * 100:6.2f}%  → 群体模型{verdict}")
        if a_ <= 0.55:
            print(f"      群体失效时，收缩会把个体权重拉向一个无效的平均："
                  f"D {d_ * 100:.2f}% → E {e_ * 100:.2f}%")
            print("      正确动作是**关掉收缩**（κ=1，直接用个体模型），而不是照搬")
            print("      「收缩总不亏」的结论。成因看第 5 张表的「方向分歧度」。")
    print()
    print("  与上一轮（只做效价）的差别，最该看的是唤醒度这一列：")
    print("    如果唤醒度的「免费档 B−A」明显小于效价，那是一个**真结论** ——")
    print("    文献里也说唤醒度的被试内个体化收益不如效价稳定")
    print("    （MDPI Sensors 26(17):5327：DEAP 上被试内个体化给 valence +0.092 AUC,")
    print("      而 arousal 没有可靠收益）。合成数据能复现出这个差别，说明")
    print("    实验设计抓得住文献现象；复现不出，说明我们的合成器还不够真实。")
    print()


def table_quadrant(res: dict, at_n: int) -> None:
    """第 3 张表：四象限与乘法衰减。"""
    sizes = res["sizes"]
    n = at_n if at_n in sizes else min(sizes, key=lambda s: abs(s - at_n))
    print("=" * 84)
    print(f"第 3 张表 · 四象限与乘法衰减（策略 E，每类 {n} 个标注样本，个体化频带）")
    print("=" * 84)

    v_pairs = res["results"][MODE_INDIVIDUAL][G_VALENCE][T_VALENCE][n]["E"]["pair"]
    a_pairs = res["results"][MODE_INDIVIDUAL][G_AROUSAL][T_AROUSAL][n]["E"]["pair"]
    if not v_pairs or len(v_pairs) != len(a_pairs):
        print("  数据不足以做配对分析（两路必须共享同一批切分）。")
        print()
        return

    cm = {q: {q2: 0 for q2 in QUAD_ORDER} for q in QUAD_ORDER}
    tot = 0
    v_ok = a_ok = both_ok = 0
    plain_v = plain_a = 0
    for (vy, vp), (ay, ap) in zip(v_pairs, a_pairs):
        for vt, vpd, at, apd in zip(vy, vp, ay, ap):
            cm[(vt, at)][(vpd, apd)] += 1
            tot += 1
            if vt == vpd:
                v_ok += 1
                plain_v += 1
            if at == apd:
                a_ok += 1
                plain_a += 1
            if vt == vpd and at == apd:
                both_ok += 1

    if tot == 0:
        print("  无样本。")
        print()
        return

    _print_confusion(cm, tot)

    acc_v = plain_v / tot
    acc_a = plain_a / tot
    acc_q = both_ok / tot
    expect = acc_v * acc_a
    print(f"  效价 普通准确率        {acc_v * 100:6.2f}%")
    print(f"  唤醒度 普通准确率      {acc_a * 100:6.2f}%")
    print(f"  独立假设下的象限期望   {expect * 100:6.2f}%   ← 两维普通准确率之积")
    print(f"  实测四象限准确率       {acc_q * 100:6.2f}%")
    print(f"  实测 − 期望            {(acc_q - expect) * 100:+6.2f}pp")
    print()
    print("  这一段最要紧，答辩会直接问：")
    print("    · 象限准确率**必然低于任一维** —— 因为要两个维度同时判对。")
    print("      所以报「四象限 XX%」时必须同时报单维准确率与这个乘法期望，")
    print("      否则那个数字无法解释，也没法和别人的数字对比。")
    print("    · 实测若**低于**期望 → 两维误差正相关，即「这个人两个维度都难读」，")
    print("      真实数据里这是常见情形（文献：效价 88.13% × 唤醒 91.09% = 80.3%，")
    print("      实测四分类只有 67.66%）。")
    print("    · 实测若**接近**期望 → 两维误差近似独立，合成数据（两维独立注入）")
    print("      应当表现成这样。若真实数据也这样，反而要警惕。")
    print()


def _print_confusion(cm: dict, tot: int) -> None:
    names = [QUAD_NAME[q] for q in QUAD_ORDER]
    print(f"  真值→预测  " + "".join(f"{x:>9}" for x in names) + f"{'召回':>9}")
    print("  " + "-" * (12 + 9 * len(names) + 9))
    for q in QUAD_ORDER:
        row = f"  {QUAD_NAME[q]:<10}"
        s = sum(cm[q].values())
        for q2 in QUAD_ORDER:
            row += f"{cm[q][q2]:>9}"
        row += f"{(cm[q][q] / s * 100 if s else 0):>8.1f}%"
        print(row)
    print("  " + "-" * (12 + 9 * len(names) + 9))
    print()


def table_baseline(res: dict, at_n: int) -> None:
    """第 4 张表：不用脑电的基线 —— 为什么必须报平衡准确率。"""
    sizes = res["sizes"]
    n = at_n if at_n in sizes else min(sizes, key=lambda s: abs(s - at_n))
    print("=" * 84)
    print(f"第 4 张表 · 不用脑电的基线（策略 E，每类 {n} 个样本，个体化频带）")
    print("=" * 84)
    print("  (a) 原理演示：用一个人为不平衡的样本集，看两条基线各得多少")
    y_unbal = [0] * 85 + [1] * 15
    r_maj = em.evaluate(y_unbal, [0] * len(y_unbal))
    rng = random.Random(20261015)
    accs0, bals0 = [], []
    for _ in range(200):
        rr = em.evaluate(y_unbal, prior_baseline(y_unbal, len(y_unbal), rng))
        accs0.append(rr["accuracy"])
        bals0.append(rr["balanced_accuracy"])
    print("      样本：85 非正向 + 15 正向（正例率 15%）")
    print(f"      全判「非正向」     普通 {r_maj['accuracy'] * 100:6.2f}%"
          f"   平衡 {r_maj['balanced_accuracy'] * 100:6.2f}%")
    print(f"      按先验率随机猜     普通 {statistics.fmean(accs0) * 100:6.2f}%"
          f"   平衡 {statistics.fmean(bals0) * 100:6.2f}%")
    print("      → 两条都不用脑电，普通准确率却都不低。所以对外只报平衡准确率。")
    print()
    print("  (b) 本实验数据上：先验基线实际拿到多少")
    print(f"      {'目标':<24}{'特征组':<12}{'普通准确率':>12}{'平衡准确率':>12}")
    print("      " + "-" * 56)
    for tgt, g in ((T_VALENCE, G_VALENCE), (T_AROUSAL, G_AROUSAL),
                   (T_VALENCE, G_RANDOM), (T_AROUSAL, G_RANDOM)):
        slot = res["results"][MODE_INDIVIDUAL][g][tgt][n]["E"]
        accs, bals = [], []
        for y_cal, (y_true, _) in zip(slot["cal"], slot["pair"]):
            # 正例率取**校准集**（相当于"训练数据"）。
            # 拿测试集自己的比例去猜就是偷看答案 —— 第一版正是这么写错的。
            rr = em.evaluate(y_true, prior_baseline(y_cal, len(y_true), rng))
            accs.append(rr["accuracy"])
            bals.append(rr["balanced_accuracy"])
        print(f"      {TARGET_LABEL[tgt]:<24}{GROUP_SHORT[g]:<12}"
              f"{_m(accs) * 100:>11.2f}%{_m(bals) * 100:>11.2f}%")
    print("      " + "-" * 56)
    print("      注意：这里的普通准确率也退回了约 50% —— 因为本实验用**效价分层**")
    print("      切分校准集与测试集，两类样本数天然相等，「猜分布」这条捷径在本设计里")
    print("      根本不存在。**平衡切分 + 平衡准确率是双保险**，两层都堵。")
    print()
    print("      对应文献：MDPI Sensors 26(17):5327 报道一个同样不用脑电的预测器解释了")
    print("      epoch-pooled 模型超出随机部分的 42%~84% —— 那篇的评估方式没有做这种")
    print("      分层，所以那条捷径是通的。这也说明「怎么切分」和「报什么指标」同等重要。")
    print()


def _per_subject(slot: dict) -> dict[str, float]:
    """把某个槽位里所有重复、所有被试的分数按被试归并求平均。"""
    acc: dict[str, list[float]] = {}
    for s, v in zip(slot["subj"], slot["bal"]):
        if v == v:
            acc.setdefault(s, []).append(v)
    return {s: statistics.fmean(v) for s, v in acc.items()}


def table_subjects(res: dict, at_n: int | None = None) -> None:
    """第 5 张表：这批被试「彼此有多不一样」。

    合成数据：看生成器写进去的方向分歧（这是设定值，用来解释第 2 张表）。
    真实数据：看每位被试自己身上的判定效果分布 —— 这决定了「个体化」这条路线
              到底是在对谁说话，以及效果能不能只靠平均数交代。
    """
    source = res.get("source", "synthetic")
    if source != "synthetic":
        return _table_subjects_deap(res, at_n)
    print("=" * 84)
    print("第 5 张表 · 个体差异（个体化频带）")
    print("=" * 84)
    d = res["diag"][MODE_INDIVIDUAL]
    print(f"  {'被试':<7}{'PAF':>8}{'效价耦合':>10}{'唤醒度→β':>11}{'唤醒度→α':>11}")
    print("  " + "-" * 50)
    kb_vals, ka_vals = [], []
    for s in sorted(d["paf"]):
        kb, ka = d["arousal_kb"][s], d["arousal_ka"][s]
        kb_vals.append(kb)
        ka_vals.append(ka)
        print(f"  {s:<7}{d['paf'][s]:>8.2f}{d['coupling'][s]:>10.2f}"
              f"{kb:>11.2f}{ka:>11.2f}")
    print("  " + "-" * 50)
    n_kb_neg = sum(1 for v in kb_vals if v < 0)
    n_ka_neg = sum(1 for v in ka_vals if v < 0)
    cpl = list(d["coupling"].values())
    n_cpl_neg = sum(1 for v in cpl if v < 0)
    print(f"  唤醒度→β 为负（方向与多数人相反）：{n_kb_neg} / {len(kb_vals)}")
    print(f"  唤醒度→α 为负（方向与多数人相反）：{n_ka_neg} / {len(ka_vals)}")
    print(f"  效价耦合为负（方向与多数人相反）：  {n_cpl_neg} / {len(cpl)}")
    print()
    print("  方向分歧度 —— 这张表是第 2 张表那个判据的成因：")
    tot_ar = max(2 * len(kb_vals), 1)
    print(f"    效价   负向占比 {n_cpl_neg / max(len(cpl), 1) * 100:5.1f}%"
          f"   → 方向{'一致' if n_cpl_neg == 0 else '分歧'}")
    print(f"    唤醒度 负向占比 {(n_kb_neg + n_ka_neg) / tot_ar * 100:5.1f}%"
          f"   → 方向{'一致' if n_kb_neg + n_ka_neg == 0 else '分歧'}")
    print("    方向一致 → 群体模型把同一方向的证据叠加起来，权重有信号（B 档可用）")
    print("    方向分歧 → 方向相反的样本在群体平均里互相抵消，权重趋近 0")
    print("               （B 档失效，必须直接拟合个体权重）")
    print()
    print()
    print("  为什么允许「方向相反」：MDPI Sensors 26(17):5327 报告约 40% 的 qEEG 特征")
    print("  在不同被试间效应方向相反。若不允许翻转，「这个人读不出来」就只剩")
    print("  「信噪比低」一种成因，个体标定的必要性会被系统性低估。")
    print()


def _table_subjects_deap(res: dict, at_n: int | None) -> None:
    """真实数据版的第 5 张表：个体化频带启用率 + 逐被试效果分布。"""
    deap = res.get("deap") or {}
    sizes = res["sizes"]
    n = at_n if (at_n in sizes) else sizes[-1]
    print("=" * 84)
    print(f"第 5 张表 · 个体差异（真实数据，每类 {n} 个标注样本）")
    print("=" * 84)

    d = res["diag"][MODE_INDIVIDUAL]
    src = d.get("paf_source", {})
    n_est = sum(1 for v in src.values() if v == "estimated")
    n_fb = sum(1 for v in src.values() if v == "fallback")
    print(f"  个体化频带实际启用（能可靠检出 α 峰的人）：{n_est} / {n_est + n_fb}")
    print(f"  回退到通用频带（α 峰不可辨识）：            {n_fb} / {n_est + n_fb}")
    print()
    print(f"  {'被试':<9}{'PAF':>7}{'来源':>12}"
          f"{'效价B':>9}{'效价E':>9}{'唤醒B':>9}{'唤醒E':>9}")
    print("  " + "-" * 64)
    vB = _per_subject(res["results"][MODE_INDIVIDUAL][G_VALENCE][T_VALENCE][n]["B"])
    vE = _per_subject(res["results"][MODE_INDIVIDUAL][G_VALENCE][T_VALENCE][n]["E"])
    aB = _per_subject(res["results"][MODE_INDIVIDUAL][G_AROUSAL][T_AROUSAL][n]["B"])
    aE = _per_subject(res["results"][MODE_INDIVIDUAL][G_AROUSAL][T_AROUSAL][n]["E"])
    for s in sorted(d["paf"], key=lambda x: (src.get(x) != "estimated", x)):
        tag = "个体化" if src.get(s) == "estimated" else "回退"
        row = f"  {s:<9}{d['paf'][s]:>7.2f}{tag:>12}"
        for m in (vB, vE, aB, aE):
            row += f"{m.get(s, float('nan')) * 100:>8.1f}%" if s in m else f"{'—':>9}"
        print(row)
    print("  " + "-" * 64)

    for name, m in (("效价 B 档", vB), ("效价 E 档", vE),
                    ("唤醒度 B 档", aB), ("唤醒度 E 档", aE)):
        vals = sorted(m.values())
        if not vals:
            continue
        above = sum(1 for v in vals if v > 0.55)
        print(f"  {name:<10} 中位数 {statistics.median(vals) * 100:5.1f}%   "
              f"最低 {vals[0] * 100:5.1f}%   最高 {vals[-1] * 100:5.1f}%   "
              f"高于 55% 的被试 {above}/{len(vals)}")
    print()
    print("  读这张表：")
    print("    · 关键**不是**平均准确率，而是「有没有一批人明显高于 55%」。")
    print("      一个人的情绪判定只有在他自己身上成立才有意义 ——")
    print("      平均 60% 可能是「半数人 70%、半数人 50%」，也可能真的是「人人 60%」，")
    print("      这两种情况对应的产品设计完全不同。")
    print("    · PAF 来源那一列必须一起看：回退的个体，第一级个性化根本没启用，")
    print("      他的分数不能拿来证明「个体化频带有用」。")
    print()


def caveats(res: dict) -> None:
    print("=" * 84)
    print("诚实性说明（这几条必须原样写进方案，不能省）")
    print("=" * 84)
    if res.get("source") == "deap":
        deap = res.get("deap") or {}
        n_fb = deap.get("n_fallback", 0)
        n_est = deap.get("n_estimated", 0)
        print("  ① 数字来自 **DEAP 公开数据集**（32 被试 × 40 试次，128 Hz，32 导）。")
        print("     它是真实脑电，但**不是本项目的目标场景**：被试是坐着重看音乐视频，")
        print("     情绪由视频诱发、由被试事后自评标记，不是「长时间学习压力下的自然情绪」。")
        print("  ② 标签读的是官方自评表 Metadata/participant_ratings.xls，")
        print("     **不是** .dat 自带的 labels —— 后者每个被试的效价/唤醒度都被")
        print("     「关于中性点折叠」过（`--check` 有逐位审计）。")
        print("  ③ 阈值用**每位被试自己的评分中位数**二分，不用固定 5 分。")
        print("     这是本项目 C 档「阈值按人校准」的落地。代价：中位数二分人为造出")
        print("     类别平衡，于是「不用脑电的基线」在这套切分下恒为 50% ——")
        print("     第 4 张表那套「类别不平衡」防守在真实数据路径上**不成立**，")
        print("     防守要靠跨被试对照（识别个体 vs 读情绪）。")
        print(f"  ④ 个体化频带只在 {n_est} / {n_est + n_fb} 位被试上真正启用；")
        print(f"     另有 {n_fb} 位的 α 峰在睁眼状态下不可辨识，已回退通用频带。")
        print("     把两批混在一起求平均，会系统性低估个体化的作用。")
        print("  ⑤ **禁止**用它主张跨被试泛化。DEAP 上识别「这是谁」的准确率接近 1.0，")
        print("     跨被试情绪解码在文献里会掉到随机水平（valence 0.493 / arousal 0.447，")
        print("     MDPI Sensors 26(17):5327）。本项目的场景是「对同一个人长期有效」，")
        print("     个体内验证才是对应口径，跨被试掉下去是**预期行为**，不是缺陷。")
        print("  ⑥ 全部指标为离线测量：数据是录好的，模型是事后再跑一遍的。")
        print("     没有实时采集、没有在线闭环。方案里必须主动声明这一点。")
        print("  ⑦ 样本量档位的单位是**试次**（= 一次自评），不是窗。")
        print("     DEAP 一个 60 秒试次切 6 个 1 秒窗，所以「每类 4 个标注样本」")
        print("     = 4 个试次 = 24 个窗。合成路径 1 行 = 1 个标注，两条路径的")
        print("     『样本』不是同一个单位 —— 数字不要直接比大小，要比的是")
        print("     趋势（B−A 随 n 怎么变）与对照关系（对角 vs 非对角）。")
        print("  ⑧ 第 1 张表用的是样本量档位里**最大**的那一档，第 2~5 张表用 --at。")
        print("     前者要立的是「两维机制可分离」这一结构性事实，取最大档估计更稳；")
        print("     后者要回答「要花几次标注」，必须在同一横截面上比。两表 n 不同，")
        print("     表头已分别标出（这条以前只写在代码里，是答辩会被抓到的地方）。")
        print("  ⑨ 群体模型的训练样本每位训练被试上限 30 段（= 5 个试次），")
        print("     这是为控住纯 Python 拟合开销设的，不是方法学选择，会低估群体档。")
        print()
        return
    print("  ① 全部数字来自**合成数据**。它的作用是证明机制成立、代码路径通、")
    print("     对照设计有效 —— 不是效应量预测。真实数字须接 DEAP／DREAMER 后重跑。")
    print("  ② 合成数据里效价与唤醒度是**独立**抽取的。真实数据里两者相关，")
    print("     这会让四象限的乘法衰减规律变化，象限准确率须重算。")
    print("  ③ 合成数据的效应量偏大：生成器写入的耦合强度整齐、噪声同质，")
    print("     真实数据上跨被试 LOSO 会掉到随机水平附近（文献 0.493 / 0.447）。")
    print("  ④ 本实验用**效价**分层切分校准集/测试集，两路共用同一批样本。")
    print("     唤醒度的类别比例因此不被控制 —— 结论不受影响（用平衡准确率），")
    print("     但象限混淆矩阵的边缘分布不是人为对齐的。")
    print(f"  ⑤ 群体模型每位训练被试最多取 {POP_TRAIN_PER_SUBJECT} 段，"
          "是为控住纯 Python 的拟合开销，")
    print("     不是方法学选择。真实数据上样本更多，这个上限应当放开。")
    print()


# ============================================================================
# 第七部分 · 自测
# ============================================================================

def cmd_self_test() -> int:
    ok = True
    fs = em.DEFAULT_FS

    print("=" * 78)
    print("自测 ① 特征对齐：ALL 组必须与 emotion_measure 的 132 维逐位相同")
    print("=" * 78)
    rng = random.Random(5)
    epoch = [[rng.gauss(0, 1) + (1.4 if (i % 13 == 0) else 0.0)
              for i in range(512)] for _ in range(len(em.DEAP_CHANNELS))]
    blocks = extract_blocks(epoch, fs, em.BANDS)
    mine = vec(blocks, group_keys(G_ALL, em.BANDS))
    ref = em.extract_features(epoch, fs, compact=False)
    same = len(mine) == len(ref) and all(
        abs(a - b) < 1e-12 for a, b in zip(mine, ref))
    print(f"  ALL 组维度 {len(mine)}，emotion_measure 维度 {len(ref)}")
    print(f"  逐位最大偏差 {max((abs(a - b) for a, b in zip(mine, ref)), default=0):.3e}")
    if same:
        print("  [通过] 132 维完全一致 —— 按机制分组没有改变原有特征")
    else:
        print("  [未通过] 特征与 emotion_measure 不一致，分组实现有偏差")
        ok = False

    print()
    print("=" * 78)
    print("自测 ② 唤醒度方向翻转：个体增益的符号必须真的改变信号里的效应方向")
    print("=" * 78)
    recs, rest, _ = bc.synth_with_paf(
        n_subjects=3, n_epochs=16, seed=11, compact=True, rest_seconds=40.0,
        arousal_beta_lo=AROUSAL_BETA_RANGE[0], arousal_beta_hi=AROUSAL_BETA_RANGE[1],
        arousal_alpha_lo=AROUSAL_ALPHA_RANGE[0], arousal_alpha_hi=AROUSAL_ALPHA_RANGE[1],
    )
    # 只探两个后部电极 —— 自测必须保持在秒级，不能走完整的 extract_blocks
    probe = em.OCCIPITAL[:2]

    def occ_log(epoch: list[list[float]], band: str) -> float:
        tg = em._band_targets(*em.BANDS[band])
        vals = []
        for i in probe:
            psd = em.band_powers_multi(epoch[i], fs, tg)
            vals.append(em.log_power(sum(psd.values()) / len(psd)))
        return statistics.fmean(vals)

    by_s: dict[str, list[tuple[dict, float, float]]] = {}
    for r in recs:
        by_s.setdefault(r["subject"], []).append(
            (r, occ_log(r["epoch"], "beta"), occ_log(r["epoch"], "alpha")))

    agree = checked = 0
    print(f"  {'被试':<7}{'kb':>7}{'β 效应':>10}{'ka':>7}{'α 效应':>10}")
    print("  " + "-" * 44)
    for s in sorted(by_s):
        rows = by_s[s]
        hi = [x for x in rows if x[0]["arousal"] == 1]
        lo = [x for x in rows if x[0]["arousal"] == 0]
        if len(hi) < 2 or len(lo) < 2:
            continue
        db = statistics.fmean(x[1] for x in hi) - statistics.fmean(x[1] for x in lo)
        da = statistics.fmean(x[2] for x in hi) - statistics.fmean(x[2] for x in lo)
        kb, ka = rows[0][0]["arousal_kb"], rows[0][0]["arousal_ka"]
        sb = "+" if db > 0 else "−"
        sa = "+" if da > 0 else "−"
        exp_b = "+" if kb > 0 else "−"
        exp_a = "−" if ka > 0 else "+"   # α 属"抑制"：ka>0 时唤醒升高 → α 下降
        print(f"  {s:<7}{kb:>7.2f}{sb:>10}{ka:>7.2f}{sa:>10}")
        checked += 1
        if sb == exp_b and sa == exp_a:
            agree += 1
    print("  " + "-" * 44)
    if checked and agree == checked:
        print(f"  [通过] {agree}/{checked} 位被试的效应方向与个体增益符号一致")
    else:
        print(f"  [未通过] 只有 {agree}/{checked} 一致，方向翻转机制有问题")
        ok = False

    print()
    print("=" * 78)
    print("自测 ③ 特征组：维度一致、互不重叠、对照组的键确实与情绪无关")
    print("=" * 78)
    bands = dict(em.BANDS)
    shapes = {g: len(group_keys(g, bands)) for g in MATRIX_GROUPS}
    print(f"  各组维度：{shapes}")
    keys_v = set(group_keys(G_VALENCE, bands))
    keys_a = set(group_keys(G_AROUSAL, bands))
    overlap = keys_v & keys_a
    recs2, _, _ = bc.synth_with_paf(n_subjects=1, n_epochs=16, seed=21,
                                    coupling_lo=0.5, coupling_hi=0.5,
                                    arousal_beta_lo=1.5, arousal_beta_hi=1.5,
                                    arousal_alpha_lo=1.5, arousal_alpha_hi=1.5)
    # 对照组：γ 的 log 功率对 label / arousal 应当几乎无差异。
    # 直接按 CONTROL_KEYS 指的通道算（不走完整 extract_blocks，保持自测秒级）。
    g_tg = em._band_targets(*em.BANDS["gamma"])
    ctrl_ch = [int(k.split("_")[1]) for k in CONTROL_KEYS]

    def ctrl_log(epoch: list[list[float]]) -> float:
        vals = []
        for i in ctrl_ch:
            psd = em.band_powers_multi(epoch[i], fs, g_tg)
            vals.append(em.log_power(sum(psd.values()) / len(psd)))
        return statistics.fmean(vals)

    # 要比较的是**两组均值之差**，不是"逐段加减累加" ——
    # 后者会随段数线性膨胀，阈值根本定不出来（第一版就写错了这一点）。
    hi_lab, lo_lab, hi_ar, lo_ar = [], [], [], []
    for r in recs2:
        v = ctrl_log(r["epoch"])
        (hi_lab if r["label"] == 1 else lo_lab).append(v)
        (hi_ar if r["arousal"] == 1 else lo_ar).append(v)
    d_lab = statistics.fmean(hi_lab) - statistics.fmean(lo_lab)
    d_ar = statistics.fmean(hi_ar) - statistics.fmean(lo_ar)
    print(f"  效价组 ∩ 唤醒度组 = {overlap if overlap else '空集'}")
    print(f"  对照组（γ）随效价的均值差 {d_lab:+.4f}，随唤醒度的均值差 {d_ar:+.4f}")
    print("  （单位是 log10 功率，0.02 约相当于 5% 的功率差）")
    if (len(set(shapes.values())) == 1 and not overlap
            and abs(d_lab) < 0.15 and abs(d_ar) < 0.15):
        print("  [通过] 三组同维度、无重叠，对照组与两个标签的关联都在噪声量级")
    else:
        print("  [未通过] 分组定义有问题")
        ok = False

    print()
    print("=" * 78)
    print("自测 ④ 先验基线：普通准确率会被它骗到，平衡准确率不会")
    print("=" * 78)
    r3 = random.Random(9)
    y_true = [0] * 85 + [1] * 15
    # (a) 全判多数类 —— 最极端的"骗子"：普通准确率 = 多数类比例
    r_maj = em.evaluate(y_true, [0] * len(y_true))
    # (b) 按训练集正例率随机猜 —— 文献里那条"完全不用脑电"的基线
    accs, bals = [], []
    for _ in range(200):
        pred = prior_baseline(y_true, len(y_true), r3)
        rr = em.evaluate(y_true, pred)
        accs.append(rr["accuracy"])
        bals.append(rr["balanced_accuracy"])
    a_mean, b_mean = statistics.fmean(accs), statistics.fmean(bals)
    print("  样本：85 个非正向 + 15 个正向（正例率 15%）")
    print(f"  (a) 全判「非正向」   普通 {r_maj['accuracy'] * 100:6.2f}%"
          f"   平衡 {r_maj['balanced_accuracy'] * 100:6.2f}%")
    print(f"  (b) 按先验率随机猜   普通 {a_mean * 100:6.2f}%   平衡 {b_mean * 100:6.2f}%")
    print("      注：随机猜的普通准确率不是 85% 而是约 74.5% ——")
    print("          理论值 = p² + (1−p)²  (p = 0.15)。两者都远高于平衡准确率。")
    if (abs(r_maj["balanced_accuracy"] - 0.5) < 1e-9
            and a_mean > 0.70 and abs(b_mean - 0.5) < 0.06):
        print("  [通过] 两条不用脑电的基线：普通准确率都不低，平衡准确率都退回 50%")
    else:
        print("  [未通过] 基线的两个指标关系不符合预期")
        ok = False

    print()
    print("=" * 78)
    print("自测 ⑤ 四象限：独立误差时，象限准确率应等于两维普通准确率之积")
    print("=" * 78)
    # 独立地制造两维的"真值"与"判对与否"：三者都独立抽取。
    # ⚠️ 这里不能用"两维错位互不重叠"的构造 —— 那是负相关，
    #    象限准确率会低于乘法期望，反而验证不了乘法关系（第一版踩过这个坑）。
    rng5 = random.Random(1234)
    N = 2000
    vy2, vp2, ay2, ap2 = [], [], [], []
    for _ in range(N):
        v = rng5.randint(0, 1)
        a = rng5.randint(0, 1)
        vy2.append(v)
        ay2.append(a)
        vp2.append(v if rng5.random() < 0.8 else 1 - v)
        ap2.append(a if rng5.random() < 0.8 else 1 - a)
    tot = N
    v_ok = sum(1 for x, y in zip(vy2, vp2) if x == y) / tot
    a_ok = sum(1 for x, y in zip(ay2, ap2) if x == y) / tot
    both = sum(1 for x, y, z, w in zip(vy2, vp2, ay2, ap2)
               if x == y and z == w) / tot
    # 用报表里那套混淆矩阵算法再算一遍，确认两种算法一致
    cm = {q: {q2: 0 for q2 in QUAD_ORDER} for q in QUAD_ORDER}
    for x, y, z, w in zip(vy2, vp2, ay2, ap2):
        cm[(x, z)][(y, w)] += 1
    both_fn = sum(cm[q][q] for q in QUAD_ORDER) / tot
    print(f"  效价 普通准确率         {v_ok * 100:6.2f}%")
    print(f"  唤醒度 普通准确率       {a_ok * 100:6.2f}%")
    print(f"  两维之积（独立期望）     {v_ok * a_ok * 100:6.2f}%")
    print(f"  实测象限准确率          {both * 100:6.2f}%")
    print(f"  混淆矩阵对角和          {both_fn * 100:6.2f}%")
    if abs(both_fn - both) < 1e-12 and abs(both - v_ok * a_ok) < 0.02:
        print("  [通过] 两维独立时象限准确率等于两维之积 —— 乘法衰减是结构性的")
    else:
        print("  [未通过] 象限组合的算法与乘法关系不符")
        ok = False

    print()
    print("=" * 78)
    print("自测结论：" + ("全部通过，可以跑 --demo 了" if ok else "有未通过项，先修"))
    print("=" * 78)
    return 0 if ok else 1


# ============================================================================
# 第八部分 · 命令行
# ============================================================================

def cmd_demo(args) -> int:
    sizes = tuple(int(x) for x in args.sizes.split(",") if x.strip())
    print("=" * 84)
    print("二维情绪判定实验：效价 × 唤醒度")
    print("=" * 84)
    gs = MATRIX_GROUPS + ((G_ALL,) if args.with_all else ())
    is_deap = (args.source == "deap")

    if is_deap:
        print(f"  数据来源：DEAP 特征表（{args.blocks_csv}）")
        print(f"  特征组：" + "、".join(GROUP_LABEL[g] for g in gs))
        print(f"  样本量档位 {list(sizes)} —— 单位是**试次**（= 一次自评），"
              f"不是窗；每档重复 {args.repeats} 次")
        print(f"  真值：官方自评表效价/唤醒度，"
              f"按{'被试自身中位数' if args.label_scheme == LABEL_MEDIAN else '固定 5 分'}二分")
        print(f"  切分单位：**试次**（同一试次的全部窗整体进同一侧，防止泄漏）")
        print(f"  提醒：DEAP 的标注是试次级，一个试次切 6 个 1 秒窗。")
        print(f"        所以「每类 {list(sizes)[0]} 个标注样本」= {list(sizes)[0]} 个试次 = "
              f"{list(sizes)[0] * 6} 个窗，")
        print(f"        与合成路径（1 行 = 1 个标注）的『样本』不是同一个单位，")
        print(f"        两条路径的数字不要直接比大小，要比的是**趋势与对照关系**。")
        print()
    else:
        print(f"  {args.subjects} 位被试 × 每人 {args.epochs} 段，"
              f"{em.DEFAULT_FS:.0f} Hz，每段 {em.DEFAULT_DUR:.1f} 秒")
        print("  特征组：" + "、".join(GROUP_LABEL[g] for g in gs))
        print(f"  样本量档位 {list(sizes)}，每档重复 {args.repeats} 次")
        print(f"  真值：合成时写入的效价与唤醒度标签（真实项目里来自被试自评量表）")
        print()

    res = run_experiment(args.subjects, args.epochs, args.rest_windows,
                         sizes, args.repeats, args.with_all, args.seed,
                         source=args.source, blocks_csv=args.blocks_csv,
                         blocks_meta=args.blocks_meta,
                         label_scheme=args.label_scheme)

    at_n = args.at
    table_matrix(res)
    table_ladder(res, at_n)
    table_quadrant(res, at_n)
    table_baseline(res, at_n)
    table_subjects(res, at_n)
    caveats(res)
    if is_deap:
        print("  复现：python3 emotion_map.py --demo --source deap "
              f"--blocks-csv {args.blocks_csv} "
              f"--repeats {args.repeats} --sizes {args.sizes} --at {at_n}")
    else:
        print("  复现：python3 emotion_map.py --demo "
              f"--subjects {args.subjects} --epochs {args.epochs} "
              f"--repeats {args.repeats} --sizes {args.sizes}")
    print()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="二维情绪判定：效价 × 唤醒度（脑电 → 四象限）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 --self-test 确认能跑，再跑 --demo 看交叉矩阵。\n"
               "--source deap 走真实数据（需先跑 deap_prepare.py --prepare）。",
    )
    ap.add_argument("--self-test", action="store_true", help="自测（秒级）")
    ap.add_argument("--demo", action="store_true", help="完整实验")
    ap.add_argument("--source", choices=("synthetic", "deap"), default="synthetic",
                    help="数据来源，默认 synthetic")
    ap.add_argument("--blocks-csv", default=None,
                    help="--source deap 时的特征表路径")
    ap.add_argument("--blocks-meta", default=None,
                    help="特征表配套的 meta json（默认同名 _meta.json）")
    ap.add_argument("--label-scheme", choices=LABEL_SCHEMES, default=LABEL_MEDIAN,
                    help="标注方案：median=被试自身中位数二分（默认），fixed=固定 5 分")
    ap.add_argument("--with-all", action="store_true",
                    help="把 132 维全特征组也纳入交叉矩阵（明显变慢）")
    ap.add_argument("--subjects", type=int, default=DEFAULT_SUBJECTS)
    ap.add_argument("--epochs", type=int, default=DEFAULT_EPOCHS)
    ap.add_argument("--rest-windows", type=int, default=DEFAULT_REST_WINDOWS)
    ap.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    ap.add_argument("--sizes", default=",".join(str(s) for s in DEFAULT_SIZES),
                    help="样本量档位，逗号分隔")
    ap.add_argument("--at", type=int, default=4, help="报表用哪个档位做横截面")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    if args.blocks_csv is None and args.source == "deap":
        args.blocks_csv = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "data", "deap_blocks.csv")

    if args.self_test:
        return cmd_self_test()
    if args.demo:
        return cmd_demo(args)
    ap.print_help()
    print()
    print("提示：先跑 python3 emotion_map.py --self-test")
    return 0


if __name__ == "__main__":
    sys.exit(main())

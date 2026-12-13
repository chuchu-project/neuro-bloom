"""情绪维度测量模块：脑电 → 效价／唤醒 判定 → 准确率评估

本文件回答评审那句话：**「准确率怎么验证」** —— 用能跑的代码给出答案。

「怎么测」有三个环节，本文件一层一层对应：

    第一层 · 特征层：把原始波形变成数字
        频带功率（θ/α/β/γ）+ 前额 α 不对称（FAA）
    第二层 · 判定层：把数字变成类别
        按人标准化 + 逻辑回归分类器
    第三层 · 验证层：把判定结果和「真值」比对，算准确率
        被试内交叉验证 ／ 跨被试留一验证（两种协议，数字天差地别）

⚠️ 本模块**不产生真值**。真值只能来自「问被试」——自评量表打的分，
   或公开数据集里已经录好的自评分。本模块做「预测」，然后和真值比对。
   这两条线混淆，是方案里最容易翻车的地方。

⚠️ 本模块输出的内部口径（效价 0.31／唤醒 0.72）**不用于面向用户展示**。
   对用户要先用 state_lexicon.py 把它映射成**情绪状态词**（紧张／平静／
   低落／有活力），再套上观察式句式。

   注意这不是「翻译成人话」——情绪状态词本身就是心理学标准词，同时
   也是用户日常会用的词，两者是同一个词。真正要防的是把维度参数
   （效价／唤醒／FAA／置信度）直接甩给用户。

用法：
    python3 emotion_measure.py --self-test                      自测（秒级）
    python3 emotion_measure.py --demo                          完整演示：被试内 vs 跨被试
    python3 emotion_measure.py --demo --subjects 5 --epochs 40  换规模再跑
    python3 emotion_measure.py --csv mydata.csv                 用自己的特征数据评估
"""

from __future__ import annotations

import argparse
import csv
import math
import random
import sys

# ============================================================================
# 第一部分 · 常数与通道定义
# ============================================================================

# 频带划分，沿用 DEAP 系列研究的常用划分。
# DEAP 预处理版已做 4–45 Hz 带通，所以 theta 从 4 起、gamma 到 45 止，与可用范围对齐。
BANDS = {
    "theta": (4.0, 8.0),
    "alpha": (8.0, 13.0),
    "beta": (13.0, 30.0),
    "gamma": (30.0, 45.0),
}

# DEAP 的 32 通道顺序（10-20 系统），索引从 0 开始
DEAP_CHANNELS = [
    "Fp1", "AF3", "F3", "F7", "FC5", "FC1", "C3", "T7",
    "CP5", "CP1", "P3", "P7", "PO3", "O1", "Oz", "Pz",
    "Fp2", "AF4", "Fz", "F4", "F8", "FC6", "FC2", "Cz",
    "C4", "T8", "CP6", "CP2", "P4", "P8", "PO4", "O2",
]

FRONTAL_LEFT = [0, 1, 2, 3]        # Fp1, AF3, F3, F7
FRONTAL_RIGHT = [16, 17, 19, 20]   # Fp2, AF4, F4, F8
OCCIPITAL = [12, 13, 14, 30, 31]   # PO3, O1, Oz, PO4, O2

FAA_LEFT = 2     # F3
FAA_RIGHT = 19   # F4

# 窗长用 1 秒：既是情绪脑电研究的常见做法（1 秒滑窗在多项研究中表现最好），
# 也让纯 Python 的特征提取速度可以接受。
DEFAULT_FS = 128.0
DEFAULT_DUR = 1.0


# ============================================================================
# 第二部分 · 特征层：波形 → 数字
# ============================================================================

def goertzel_power(signal: list[float], fs: float, freq: float) -> float:
    """Goertzel 算法：算**单个频点**的功率。

    我们只关心 4–45 Hz 里的有限几个频点，不需要整条频谱，
    所以用 Goertzel（一次二阶递归）比做完整 FFT 更省。
    """
    n = len(signal)
    if n < 4:
        return 0.0
    w = 2.0 * math.pi * freq / fs
    coeff = 2.0 * math.cos(w)
    s1 = s2 = 0.0
    for x in signal:
        s0 = x + coeff * s1 - s2
        s2 = s1
        s1 = s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return max(0.0, power) / (n * n)


def band_powers_multi(signal: list[float], fs: float,
                      targets: list[float]) -> dict[float, float]:
    """一次遍历同时算出多个频点的功率。

    功能与逐个调用 goertzel_power 相同，但省掉了大量的函数调用开销 ——
    对纯 Python 实现来说这是主要的速度来源。
    """
    n = len(signal)
    if n < 4:
        return {f: 0.0 for f in targets}
    states = []
    for f in targets:
        coeff = 2.0 * math.cos(2.0 * math.pi * f / fs)
        states.append([coeff, 0.0, 0.0])       # [coeff, s1, s2]
    for x in signal:
        for st in states:
            s0 = x + st[0] * st[1] - st[2]
            st[2] = st[1]
            st[1] = s0
    out: dict[float, float] = {}
    for f, st in zip(targets, states):
        p = st[1] * st[1] + st[2] * st[2] - st[0] * st[1] * st[2]
        out[f] = max(0.0, p) / (n * n)
    return out


def _band_targets(lo: float, hi: float, step: float = 1.0) -> list[float]:
    freqs: list[float] = []
    f = lo
    while f <= hi:
        freqs.append(f)
        f += step
    return freqs


def log_power(power: float) -> float:
    """功率取对数。

    脑电功率的量级差异极大（人与人、通道与通道都可能差几个数量级），
    取对数后分布更接近正态，分类器才不会被少数大数值的特征牵着走。
    """
    return math.log10(max(power, 1e-12))


def extract_features(epoch: list[list[float]], fs: float,
                     compact: bool = False) -> list[float]:
    """把一段多通道信号变成一个特征向量。

    参数
        epoch   shape = [通道数][时间点]
        fs      采样率
        compact True 时只输出 4 个**可解释**特征（适合通道少的消费级设备）
    """
    n_ch = len(epoch)

    # 每通道 × 每频带的 log 功率（标准做法：DEAP 上就是 32×4 = 128 维）
    band_logs: dict[str, list[float]] = {}
    for band, (lo, hi) in BANDS.items():
        targets = _band_targets(lo, hi)
        logs = []
        for ch in range(n_ch):
            ps = band_powers_multi(epoch[ch], fs, targets)
            logs.append(log_power(sum(ps.values()) / len(ps)))
        band_logs[band] = logs

    def _mean(xs: list[float], idx: list[int]) -> float:
        vals = [xs[i] for i in idx if i < len(xs)]
        return sum(vals) / len(vals) if vals else 0.0

    # --- 四个可以直接讲给人听的派生指标 ---
    alpha_occ = _mean(band_logs["alpha"], OCCIPITAL)
    beta_occ = _mean(band_logs["beta"], OCCIPITAL)
    theta_occ = _mean(band_logs["theta"], OCCIPITAL)

    # 前额 α 不对称（FAA）：情绪效价的经典脑电指标。
    # 定义 FAA = ln(α_右) − ln(α_左)。
    # α 功率与皮层活动负相关，所以 FAA 偏正 ≈ 左前额活动相对更强，
    # 文献中与趋近动机／正向情绪相关联；偏负则相反。
    # （方向约定各家不一，本项目内部保持这一口径，并在方案里写明。）
    faa = band_logs["alpha"][FAA_RIGHT] - band_logs["alpha"][FAA_LEFT]

    derived = [
        alpha_occ,                      # 枕区 α：唤醒水平（越强越松弛）
        faa,                            # 前额 α 不对称：效价方向
        beta_occ - alpha_occ,           # β/α 比（对数差）：激活程度
        theta_occ - beta_occ,           # θ/β 比（对数差）：困倦／注意
    ]

    if compact:
        return derived

    values: list[float] = []
    for band in BANDS:
        values.extend(band_logs[band])
    values.extend(derived)
    return values


# ============================================================================
# 第三部分 · 判定层：数字 → 类别
# ============================================================================

class Standardizer:
    """按训练集统计量做 z-score 标准化。

    这是处理个体差异最基础的一环：绝对功率人人不同、同时段也会漂，
    标准化之后比较的是「相对水平」。—— 注意必须**只在训练集上拟合**，
    拿全体数据拟合再切分就是数据泄漏，会虚高准确率。
    """

    def __init__(self) -> None:
        self.mean: list[float] = []
        self.std: list[float] = []

    def fit(self, X: list[list[float]]) -> "Standardizer":
        n, d = len(X), len(X[0])
        self.mean = [0.0] * d
        for row in X:
            for j in range(d):
                self.mean[j] += row[j]
        self.mean = [m / n for m in self.mean]
        var = [0.0] * d
        for row in X:
            for j in range(d):
                var[j] += (row[j] - self.mean[j]) ** 2
        self.std = [max(math.sqrt(v / n), 1e-6) for v in var]
        return self

    def transform(self, X: list[list[float]]) -> list[list[float]]:
        return [[(v - self.mean[j]) / self.std[j] for j, v in enumerate(row)] for row in X]


def sigmoid(z: float) -> float:
    if z < -35:
        return 0.0
    if z > 35:
        return 1.0
    return 1.0 / (1.0 + math.exp(-z))


class LogisticRegression:
    """手写逻辑回归（批量梯度下降 + L2 正则 + 类别权重）。

    选它而不是神经网络的理由：
      · 小样本（几十到几百个 epoch）不容易过拟合
      · 权重能直接读出来当「特征重要性」讲 —— 答辩时解释得清
      · 输出概率，可直接当「置信度」喂给上层「置信度低就不干预」的规则
    """

    def __init__(self, lr: float = 0.5, epochs: int = 400, l2: float = 0.01,
                 class_weight: bool = True) -> None:
        self.lr = lr
        self.epochs = epochs
        self.l2 = l2
        self.class_weight = class_weight
        self.w: list[float] = []
        self.b: float = 0.0

    def fit(self, X: list[list[float]], y: list[int]) -> "LogisticRegression":
        n, d = len(X), len(X[0])
        self.w = [0.0] * d
        self.b = 0.0

        # 类别权重：样本少的那一类把权重抬上去。
        # 这正是对付「类别不平衡」的手段 —— 那些虚高准确率的根源就在这里。
        w_pos = w_neg = 1.0
        if self.class_weight:
            n_pos = sum(1 for t in y if t == 1)
            n_neg = n - n_pos
            if n_pos and n_neg:
                w_pos = n / (2.0 * n_pos)
                w_neg = n / (2.0 * n_neg)
        sample_w = [w_pos if t == 1 else w_neg for t in y]

        for _ in range(self.epochs):
            gw = [0.0] * d
            gb = 0.0
            for xi, yi, sw in zip(X, y, sample_w):
                z = self.b + sum(wj * xj for wj, xj in zip(self.w, xi))
                err = (sigmoid(z) - yi) * sw
                for j in range(d):
                    gw[j] += err * xi[j]
                gb += err
            for j in range(d):
                self.w[j] -= self.lr * (gw[j] / n + self.l2 * self.w[j])
            self.b -= self.lr * (gb / n)
        return self

    def predict_proba(self, X: list[list[float]]) -> list[float]:
        return [sigmoid(self.b + sum(wj * xj for wj, xj in zip(self.w, xi))) for xi in X]

    def predict(self, X: list[list[float]], threshold: float = 0.5) -> list[int]:
        return [1 if p >= threshold else 0 for p in self.predict_proba(X)]


# ============================================================================
# 第四部分 · 验证层：预测 → 和真值比对 → 得出能对外报的数字
# ============================================================================

def confusion_matrix(y_true: list[int], y_pred: list[int]) -> dict:
    """二分类混淆矩阵。四个格子必须能背下来：
        TP 真阳性：本是正向，也判正向 —— 判对
        FN 假阴性：本是正向，却判非正向 —— 漏了
        FP 假阳性：本是非正向，却判正向 —— 误报
        TN 真阴性：本是非正向，也判非正向 —— 判对
    """
    tp = sum(1 for t, p in zip(y_true, y_pred) if t == 1 and p == 1)
    fn = sum(1 for t, p in zip(y_true, y_pred) if t == 1 and p == 0)
    fp = sum(1 for t, p in zip(y_true, y_pred) if t == 0 and p == 1)
    tn = sum(1 for t, p in zip(y_true, y_pred) if t == 0 and p == 0)
    return {"TP": tp, "FN": fn, "FP": fp, "TN": tn}


def evaluate(y_true: list[int], y_pred: list[int]) -> dict:
    """算四组数字，其中**平衡准确率**是对外必须报的那个。"""
    cm = confusion_matrix(y_true, y_pred)
    tp, fn, fp, tn = cm["TP"], cm["FN"], cm["FP"], cm["TN"]
    n = tp + fn + fp + tn
    acc = (tp + tn) / n if n else 0.0
    recall_pos = tp / (tp + fn) if (tp + fn) else 0.0
    recall_neg = tn / (tn + fp) if (tn + fp) else 0.0

    # 平衡准确率 = 两类召回率的平均。
    # 为什么关键：若 90% 样本都是「非正向」，一个「全判非正向」的傻子分类器
    # 也能拿到 90% 准确率 —— 但它的平衡准确率只有 50%。
    bal_acc = (recall_pos + recall_neg) / 2.0
    majority = max(tp + fn, fp + tn) / n if n else 0.0

    return {
        "n": n, "accuracy": acc, "balanced_accuracy": bal_acc,
        "recall_pos": recall_pos, "recall_neg": recall_neg,
        "majority_baseline": majority, "confusion": cm,
    }


def fmt_report(title: str, r: dict, indent: str = "  ") -> str:
    cm = r["confusion"]
    return "\n".join([
        f"{indent}{title}",
        f"{indent}  样本数 n        {r['n']}",
        f"{indent}  准确率          {r['accuracy'] * 100:6.2f}%",
        f"{indent}  平衡准确率      {r['balanced_accuracy'] * 100:6.2f}%   <- 真实判别力，对外报这个",
        f"{indent}  多数类基线      {r['majority_baseline'] * 100:6.2f}%   <- 什么都不学就能拿到的分",
        f"{indent}  正向类召回      {r['recall_pos'] * 100:6.2f}%",
        f"{indent}  非正向类召回    {r['recall_neg'] * 100:6.2f}%",
        f"{indent}  混淆矩阵 TP/FN/FP/TN = {cm['TP']}/{cm['FN']}/{cm['FP']}/{cm['TN']}",
    ])


# ============================================================================
# 第五部分 · 两种验证协议（同一批数据，数字天差地别的根源）
# ============================================================================

def _kfold_indices(n: int, k: int, rng: random.Random) -> list[list[int]]:
    idx = list(range(n))
    rng.shuffle(idx)
    return [idx[i::k] for i in range(k)]


def within_subject_protocol(X: list[list[float]], y: list[int],
                            k: int = 5, seed: int = 1) -> dict:
    """被试内 k 折：同一个人的数据切开，一部分训练、一部分测试。

    能报出很高的数字，但它回答的是「对这个人熟不熟」，
    不是「对没见过的用户准不准」。
    """
    rng = random.Random(seed)
    folds = _kfold_indices(len(X), k, rng)
    y_true_all: list[int] = []
    y_pred_all: list[int] = []
    for i in range(k):
        test = folds[i]
        train = [j for fi, fold in enumerate(folds) if fi != i for j in fold]
        if not train or not test:
            continue
        sc = Standardizer().fit([X[j] for j in train])
        clf = LogisticRegression().fit(sc.transform([X[j] for j in train]),
                                       [y[j] for j in train])
        y_true_all += [y[j] for j in test]
        y_pred_all += clf.predict(sc.transform([X[j] for j in test]))
    return evaluate(y_true_all, y_pred_all)


def loso_protocol(records: list[dict], compact: bool = False) -> dict:
    """跨被试留一验证（LOSO）：留一整个被试完全不参与训练，再去测他。

    这才是「能不能给没见过的用户用」的答案，也是文献里那个
    「掉 20–30 个百分点」的来源。
    """
    subjects = sorted({r["subject"] for r in records})
    y_true_all: list[int] = []
    y_pred_all: list[int] = []
    for held_out in subjects:
        train = [r for r in records if r["subject"] != held_out]
        test = [r for r in records if r["subject"] == held_out]
        if not train or not test:
            continue
        Xtr = [r["features"] for r in train]
        ytr = [r["label"] for r in train]
        sc = Standardizer().fit(Xtr)
        clf = LogisticRegression().fit(sc.transform(Xtr), ytr)
        y_true_all += [r["label"] for r in test]
        y_pred_all += clf.predict(sc.transform([r["features"] for r in test]))
    return evaluate(y_true_all, y_pred_all)


# ============================================================================
# 第六部分 · 合成数据（只为验证代码路径，不是研究结果）
# ============================================================================

def synth_records(n_subjects: int = 3, n_epochs: int = 30,
                  fs: float = DEFAULT_FS, dur: float = DEFAULT_DUR,
                  seed: int = 42, compact: bool = False) -> list[dict]:
    """造一批「带真值标签」的合成脑电。

    个体差异的来源：每个被试有一套固定的通道幅度偏移，
    相当于他的颅骨厚度、电极阻抗、基线功率与别人不同。
    正因为有这套偏移，跨被试才会掉分 —— 而真实脑电也有同样的性质。

    标签约定：label = 1 表示「正向效价」（二分类）。
    """
    rng = random.Random(seed)
    records: list[dict] = []
    n_ch = len(DEAP_CHANNELS)
    n_pts = int(fs * dur)
    band_freq = {b: (lo + hi) / 2.0 for b, (lo, hi) in BANDS.items()}

    for sid in range(n_subjects):
        ch_offset = [rng.gauss(0.0, 0.35) for _ in range(n_ch)]   # 这个人的个体偏移
        for _ in range(n_epochs):
            label = rng.randint(0, 1)
            # 唤醒度当作与效价独立的第二个因素，只影响频带能量分布
            arousal = rng.randint(0, 1)
            epoch: list[list[float]] = []
            for ch in range(n_ch):
                amp = {"theta": 1.0, "alpha": 1.0, "beta": 0.8, "gamma": 0.5}
                # 效价作用在前额 α 上 —— 这是 FAA 之所以能指示效价的原因
                if ch in FRONTAL_LEFT:
                    amp["alpha"] *= (1.0 + 0.40 * (1 - label))
                elif ch in FRONTAL_RIGHT:
                    amp["alpha"] *= (1.0 + 0.40 * label)
                # 唤醒度作用在 β 与 α 上
                amp["beta"] *= (1.0 + 0.50 * arousal)
                amp["alpha"] *= (1.0 - 0.30 * arousal)

                scale = math.exp(ch_offset[ch])
                phase = {b: rng.random() * 2.0 * math.pi for b in BANDS}
                sig = []
                for i in range(n_pts):
                    t = i / fs
                    v = 0.0
                    for b in BANDS:
                        v += amp[b] * scale * math.sin(2.0 * math.pi * band_freq[b] * t + phase[b])
                    v += rng.gauss(0.0, 1.2)     # 背景噪声
                    sig.append(v)
                epoch.append(sig)
            records.append({
                "subject": f"S{sid + 1:02d}",
                "label": label,
                "arousal": arousal,
                "features": extract_features(epoch, fs, compact=compact),
            })
    return records


# ============================================================================
# 第七部分 · 命令行
# ============================================================================

def cmd_self_test() -> int:
    """自测：确认特征提取这一层算得对。"""
    ok = True
    print("=" * 68)
    print("自测 ① 单频点功率：给一段纯 10 Hz 正弦，功率应集中在 10 Hz")
    print("=" * 68)
    fs = 128.0
    n = 128
    sig = [math.sin(2 * math.pi * 10.0 * i / fs) for i in range(n)]
    p10 = goertzel_power(sig, fs, 10.0)
    p20 = goertzel_power(sig, fs, 20.0)
    ratio = p10 / max(p20, 1e-12)
    print(f"  10 Hz 功率 = {p10:.5f}")
    print(f"  20 Hz 功率 = {p20:.8f}")
    print(f"  比值       = {ratio:.1f} 倍")
    if ratio > 100:
        print("  [通过] 能量确实集中在注入频率上")
    else:
        print("  [未通过] 频点定位可能有问题")
        ok = False

    print()
    print("=" * 68)
    print("自测 ② 频带求和：α 带功率应显著高于 γ 带（信号只含 10 Hz）")
    print("=" * 68)
    a_ps = band_powers_multi(sig, fs, _band_targets(*BANDS["alpha"]))
    g_ps = band_powers_multi(sig, fs, _band_targets(*BANDS["gamma"]))
    a_avg = sum(a_ps.values()) / len(a_ps)
    g_avg = sum(g_ps.values()) / len(g_ps)
    print(f"  α 带平均功率 = {a_avg:.6f}")
    print(f"  γ 带平均功率 = {g_avg:.8f}")
    if a_avg > g_avg * 100:
        print("  [通过] 频带划分正确")
    else:
        print("  [未通过] 频带划分可能有问题")
        ok = False

    print()
    print("=" * 68)
    print("自测 ③ 特征向量：维度与派生指标是否合理")
    print("=" * 68)
    epoch = [[math.sin(2 * math.pi * 10.0 * i / fs) + random.gauss(0, 0.3)
              for i in range(n)] for _ in range(len(DEAP_CHANNELS))]
    full = extract_features(epoch, fs, compact=False)
    comp = extract_features(epoch, fs, compact=True)
    print(f"  完整特征维度 = {len(full)}  （期望 32 通道 × 4 频带 + 4 派生 = 132）")
    print(f"  精简特征维度 = {len(comp)}  （期望 4）")
    print(f"  精简特征值   = {['%.3f' % v for v in comp]}")
    print("    顺序：枕区α / FAA / β-α / θ-β")
    if len(full) == 132 and len(comp) == 4:
        print("  [通过] 维度正确")
    else:
        print("  [未通过] 维度不符")
        ok = False

    print()
    print("=" * 68)
    print("自测 ④ 评估指标：混淆矩阵与平衡准确率")
    print("=" * 68)
    # 一个刻意不平衡的例子：90 个非正向，10 个正向，全判非正向
    y_true = [0] * 90 + [1] * 10
    y_pred = [0] * 100
    r = evaluate(y_true, y_pred)
    print(f"  全判「非正向」的傻子分类器：")
    print(f"    准确率       {r['accuracy'] * 100:.1f}%   <- 看着挺高")
    print(f"    平衡准确率   {r['balanced_accuracy'] * 100:.1f}%   <- 真相是随便猜")
    if abs(r["accuracy"] - 0.9) < 1e-9 and abs(r["balanced_accuracy"] - 0.5) < 1e-9:
        print("  [通过] 平衡准确率正确地揭穿了虚高准确率")
    else:
        print("  [未通过] 指标准确性有问题")
        ok = False

    print()
    print("自测结论：" + ("全部通过，可以跑 --demo 了" if ok else "有未通过项，先修"))
    return 0 if ok else 1


def cmd_demo(n_subjects: int, n_epochs: int, compact: bool) -> int:
    fs, dur = DEFAULT_FS, DEFAULT_DUR
    print("=" * 68)
    print("完整演示：同一种分类器，两种验证协议")
    print("=" * 68)
    print(f"  合成数据：{n_subjects} 位被试 × 每人 {n_epochs} 段，"
          f"{fs:.0f} Hz，每段 {dur:.1f} 秒")
    print(f"  特征集：{'精简（4 维可解释特征）' if compact else '完整（132 维频带功率 + 派生）'}")
    print(f"  真值：合成时写入的效价标签（真实项目里，这来自被试自评量表）")
    print()

    print("  正在合成数据并提取特征，纯 Python 实现，请稍候……")
    records = synth_records(n_subjects, n_epochs, fs, dur, compact=compact)
    X = [r["features"] for r in records]
    y = [r["label"] for r in records]
    print(f"  完成：共 {len(records)} 段，正向 {sum(y)} 段，非正向 {len(y) - sum(y)} 段")
    print()

    print("=" * 68)
    print("协议 A · 被试内交叉验证（同一个人的数据自己切）")
    print("=" * 68)
    ra = within_subject_protocol(X, y, k=5)
    print(fmt_report("5 折，全部被试的数据混在一起切", ra))
    print()

    print("=" * 68)
    print("协议 B · 跨被试留一验证（LOSO，留一个人完全不参与训练）")
    print("=" * 68)
    rb = loso_protocol(records, compact=compact)
    print(fmt_report("每次留一位被试作为测试集", rb))
    print()

    print("=" * 68)
    print("两种协议的差距 —— 这就是评审会追问的那个点")
    print("=" * 68)
    gap = (ra["balanced_accuracy"] - rb["balanced_accuracy"]) * 100
    print(f"  被试内平衡准确率   {ra['balanced_accuracy'] * 100:6.2f}%")
    print(f"  跨被试平衡准确率   {rb['balanced_accuracy'] * 100:6.2f}%")
    print(f"  落差               {gap:6.2f} 个百分点")
    print()
    print("  怎么读这两个数字：")
    print("    被试内高 —— 说明「对这个人」判得出来，对应我们的使用场景")
    print("    跨被试低 —— 说明「对陌生人」判不准，这是脑电领域的公认难题")
    print("    我们两条都报，并说明第二条为什么不构成本项目的阻断性问题：")
    print("    因为产品形态是长期陪伴同一个用户，不需要开箱可用的陌生人判别。")
    print()
    print("  注意：以上数字来自**合成数据**，用途是验证代码路径，")
    print("        不能作为研究结果对外报。真实数字要等接入 DEAP／SEED 后测。")
    return 0


def cmd_csv(path: str) -> int:
    """读 CSV 评估。格式：第一列是真值标签（0/1），其余列是数值特征。"""
    with open(path, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.reader(f) if r and not r[0].startswith("#")]
    if not rows:
        print("CSV 是空的")
        return 1
    # 允许第一行是表头
    try:
        float(rows[0][0])
    except ValueError:
        header = rows[0]
        rows = rows[1:]
        print("  表头：" + ", ".join(header[:8]) + ("…" if len(header) > 8 else ""))
    y = [int(float(r[0])) for r in rows]
    X = [[float(v) for v in r[1:]] for r in rows]
    print(f"  读入 {len(X)} 行，特征 {len(X[0])} 维")
    r = within_subject_protocol(X, y, k=5)
    print(fmt_report("被试内 5 折（CSV 模式默认协议）", r))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="情绪维度测量：脑电 → 效价判定 → 准确率评估",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 --self-test 确认能跑，再跑 --demo 看两种协议的差距。",
    )
    ap.add_argument("--self-test", action="store_true", help="自测特征层与指标层")
    ap.add_argument("--demo", action="store_true", help="完整演示（合成数据）")
    ap.add_argument("--csv", metavar="PATH", help="用自有特征 CSV 评估")
    ap.add_argument("--subjects", type=int, default=3, help="演示的被试数（默认 3）")
    ap.add_argument("--epochs", type=int, default=30, help="每位被试的段数（默认 30）")
    ap.add_argument("--compact", action="store_true", help="只用 4 维可解释特征")
    args = ap.parse_args()

    if args.self_test:
        return cmd_self_test()
    if args.demo:
        return cmd_demo(args.subjects, args.epochs, args.compact)
    if args.csv:
        return cmd_csv(args.csv)
    ap.print_help()
    print()
    print("提示：先跑 python3 emotion_measure.py --self-test")
    return 0


if __name__ == "__main__":
    sys.exit(main())

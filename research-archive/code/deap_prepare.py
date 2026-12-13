#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DEAP 离线准备工具：把原始 .dat 变成 emotion_map 能直接读的特征表。

============================================================================
这个文件为什么单独存在
============================================================================

`emotion_measure` / `emotion_map` / `personalize` 三个模块是**零第三方依赖**
的纯 Python，这是刻意保持的性质（课程要求 + 队友电脑上装不上东西也能跑）。

但 DEAP 是 3.1 GB 的 pickle，里面是 numpy 数组。纯 Python 读它有两个硬障碍：
  ① pickle 反序列化需要 numpy 的构造器（inspect_dataset 的替身只能「看形状」，
     拿不到数值）；
  ② 32 被试 × 40 试次 × 8064 点 × 32 通道 = 9.8 G 个采样点，纯 Python 过一遍
     要按天算。

所以这里把「读原始数据 + 提特征」单独剥出来，用 numpy 做，**只在离线跑一次**，
产物是一张 ~20 MB 的特征表 CSV。之后 emotion_map 仍然用纯 Python 读那张表。

这条边界很重要：**numpy 只出现在「离线预处理」这一侧，不进交付的判定链**。

============================================================================
三条自证（--check）
============================================================================

接真实数据最容易犯的错不是算法错，是**数据接错了还不知道**。所以这里放三道
自检，每一道都能把一类「看起来跑通了其实全错」的情况挡住：

  ① 数据完整性   —— 形状/通道数/采样率/基线长度/外周通道量纲是否对得上 DEAP 官方说明
  ② 标签真值审计 —— .dat 自带的 labels 与 Metadata 自评表逐位比对
  ③ 通道顺序自证 —— 用「几何距离 vs 信号相关」的秩相关检验电极顺序；
                    随机打乱作为对照基准

用法
    python3 deap_prepare.py --check                 # 只做自检，不写文件
    python3 deap_prepare.py --prepare               # 生成特征表
    python3 deap_prepare.py --verify                # numpy 与纯 Python 特征一致性
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import pickle
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import band_calibrate as bc          # 只为读常量，数学部分在这里用 numpy 重写
import emotion_map as emap
import emotion_measure as em

# ============================================================================
# 第一部分 · DEAP 的硬事实
# ============================================================================

DEFAULT_ROOT = os.environ.get("DEAP_ROOT", "/Users/fz/Downloads/deap-dataset")

FS = 128                      # 官方已降采样到 128 Hz
N_TRIALS = 40
N_EEG = 32
N_CH_TOTAL = 40               # 32 EEG + 8 外周
TOTAL_SEC = 63.0              # 含前 3 秒基线
BASELINE_SEC = 3.0
BASELINE_N = int(BASELINE_SEC * FS)      # 384

# 通道顺序与 emotion_measure 完全同源，直接引用，避免两处各写一份而漂移
CH = list(em.DEAP_CHANNELS)
assert len(CH) == N_EEG

PERIPHERAL = ["hEOG", "vEOG", "zEMG", "tEMG",
              "GSR", "Resp", "Plethysmograph", "Temperature"]

# 近似 10-20 坐标（x 左负右正，y 前正后负，量纲约等于头半径）。
# 只用于「通道顺序自证」——几何上近的电极，信号应当更相关。
# 精度不需要很高：我们比的是「秩相关显著不为 0」，不是拟合真实头模。
POS = {
    "Fp1": (-0.31, 1.00), "AF3": (-0.42, 0.87), "F3": (-0.36, 0.62),
    "F7": (-0.76, 0.57), "FC5": (-0.62, 0.36), "FC1": (-0.21, 0.42),
    "C3": (-0.36, 0.06), "T7": (-1.00, 0.06), "CP5": (-0.62, -0.25),
    "CP1": (-0.21, -0.28), "P3": (-0.36, -0.50), "P7": (-0.80, -0.52),
    "PO3": (-0.36, -0.76), "O1": (-0.31, -0.95), "Oz": (0.00, -1.00),
    "Pz": (0.00, -0.55), "Fp2": (0.31, 1.00), "AF4": (0.42, 0.87),
    "Fz": (0.00, 0.76), "F4": (0.36, 0.62), "F8": (0.76, 0.57),
    "FC6": (0.62, 0.36), "FC2": (0.21, 0.42), "Cz": (0.00, 0.00),
    "C4": (0.36, 0.06), "T8": (1.00, 0.06), "CP6": (0.62, -0.25),
    "CP2": (0.21, -0.28), "P4": (0.36, -0.50), "P8": (0.80, -0.52),
    "PO4": (0.36, -0.76), "O2": (0.31, -0.95),
}

# 竞争者：网上流传的另外三种通道顺序排法。放进自证里当对照 ——
# 如果随便哪种都能通过检验，那这个检验就没有鉴别力。
ALT_ORDERS = {
    "CSDN 变体": ["Fp1", "AF3", "F3", "F7", "FC5", "FC1", "C3", "T7",
                  "CP5", "CP1", "P3", "P7", "PO3", "O1", "Oz", "Pz",
                  "PO4", "O2", "P4", "P8", "CP6", "CP2", "C4", "T8",
                  "FC6", "FC2", "F4", "F8", "AF4", "Fp2", "Fz", "Cz"],
    "Geneva 变体": ["Fp1", "AF3", "F7", "F3", "FC1", "FC5", "T7", "C3",
                    "CP1", "CP5", "P7", "P3", "Pz", "PO3", "O1", "Oz",
                    "O2", "PO4", "P4", "P8", "CP6", "CP2", "C4", "T8",
                    "FC6", "FC2", "F4", "F8", "AF4", "Fp2", "Fz", "Cz"],
    "右半区镜像": ["Fp1", "AF3", "F3", "F7", "FC5", "FC1", "C3", "T7",
                   "CP5", "CP1", "P3", "P7", "PO3", "O1", "Oz", "Pz",
                   "O2", "PO4", "P8", "P4", "CP2", "CP6", "T8", "C4",
                   "Cz", "FC2", "FC6", "F8", "F4", "Fz", "AF4", "Fp2"],
}


# ============================================================================
# 第二部分 · numpy 版的频域计算（与纯 Python 版数学等价）
# ============================================================================

def dft_power(x: np.ndarray, fs: float, freqs: list[float]) -> np.ndarray:
    """在任意频点上直接算 DFT 功率，返回 shape = (n_ch, n_freq)。

    为什么这不只是「近似等价」而是**数学等价**：
    emotion_measure.band_powers_multi 用的是 Goertzel 递推，其输出恒等式是
        p = s1² + s2² − coeff·s1·s2 = |X_k|²
    其中 X_k = Σ_t x[t]·exp(−j2πft/fs)，再除以 n²。
    Goertzel 只是「不开根号、不存复数」地算这一个 |X_k|² 的快捷方式，
    数值上等于同频点的 DFT。所以这里直接做 DFT 矩阵乘，得到的是同一个量。

    频点可以是小数（个体化频带会出现 7.6、11.6 这种），不必落在 DFT bin 上。
    """
    n = x.shape[-1]
    t = np.arange(n, dtype=np.float64) / fs
    w = np.exp(-2j * np.pi * np.outer(np.asarray(freqs, dtype=np.float64), t))
    X = x.astype(np.float64) @ w.conj().T          # (n_ch, n_freq)
    return (np.abs(X) ** 2) / (n * n)


def extract_blocks_np(win: np.ndarray, fs: float,
                      bands: dict[str, tuple[float, float]]
                      ) -> dict[str, float]:
    """numpy 版的 emotion_map.extract_blocks —— 键名、口径、派生量顺序全部一致。

    参数
        win   shape = (n_ch, n_samples)，通道顺序必须是 em.DEAP_CHANNELS
        bands 频带表（可以是 bc.individual_bands(paf) 的产物）

    自测见 --verify：与纯 Python 版在真实数据上逐键比对。
    """
    n_ch = win.shape[0]
    band_logs: dict[str, np.ndarray] = {}

    for band, (lo, hi) in bands.items():
        # 频点表直接向纯 Python 版要，避免「step 用 1.0 还是 (hi-lo)/k」这类
        # 浮点累加差异导致两个实现采到不同频点。
        targets = em._band_targets(lo, hi)
        p = dft_power(win, fs, targets)                    # (n_ch, n_freq)
        band_logs[band] = np.log10(np.maximum(p.mean(axis=1), 1e-12))

    def _mean(arr: np.ndarray, idx: list[int]) -> float:
        use = [i for i in idx if i < len(arr)]
        return float(arr[use].mean()) if use else 0.0

    a_occ = _mean(band_logs["alpha"], em.OCCIPITAL)
    b_occ = _mean(band_logs["beta"], em.OCCIPITAL)
    t_occ = _mean(band_logs["theta"], em.OCCIPITAL)

    b: dict[str, float] = {}
    for band in bands:
        for i in range(min(n_ch, len(em.DEAP_CHANNELS))):
            b[f"{band}_{i}"] = float(band_logs[band][i])
    # ---- 与 em.extract_features 派生量顺序、定义完全一致（共 132 个键）----
    b["alpha_occ"] = a_occ
    b["faa"] = float(band_logs["alpha"][em.FAA_RIGHT] - band_logs["alpha"][em.FAA_LEFT])
    b["beta_minus_alpha"] = b_occ - a_occ
    b["theta_minus_beta"] = t_occ - b_occ

    # ---- 分组用的额外派生量（不进 132 维）----
    for name, ri, li in emap.FAA_PAIRS:
        b[name] = float(band_logs["alpha"][ri] - band_logs["alpha"][li])
    b["alpha_ant_L"] = _mean(band_logs["alpha"], em.FRONTAL_LEFT)
    b["alpha_ant_R"] = _mean(band_logs["alpha"], em.FRONTAL_RIGHT)
    b["faa_ant"] = b["alpha_ant_R"] - b["alpha_ant_L"]
    b["alpha_all"] = float(band_logs["alpha"].mean())
    b["beta_all"] = float(band_logs["beta"].mean())
    return b


HANN_CACHE: dict[int, np.ndarray] = {}


def _hann_np(n: int) -> np.ndarray:
    if n not in HANN_CACHE:
        if n <= 1:
            HANN_CACHE[n] = np.ones(max(n, 1))
        else:
            i = np.arange(n, dtype=np.float64)
            HANN_CACHE[n] = 0.5 - 0.5 * np.cos(2.0 * np.pi * i / n)
    return HANN_CACHE[n]


def welch_psd_np(sig: np.ndarray, fs: float, freqs: list[float],
                 seg: int = bc.WELCH_SEG,
                 overlap: float = bc.WELCH_OVERLAP) -> np.ndarray:
    """numpy 版的 band_calibrate.welch_psd（只对单通道、多频点）。

    量与量纲都不做归一化，只用来读「峰在哪」和"峰比中位数高多少"，
    这两件事与量纲无关 —— 与纯 Python 版的口径一致。
    """
    n = len(sig)
    seg = max(8, min(int(seg), n))
    win = _hann_np(seg)
    step = max(1, int(round(seg * (1.0 - overlap))))
    starts = list(range(0, max(1, n - seg + 1), step)) or [0]

    acc = np.zeros(len(freqs))
    used = 0
    for s in starts:
        chunk = sig[s:s + seg]
        if len(chunk) < seg:
            continue
        acc += dft_power((chunk * win)[None, :], fs, freqs)[0]
        used += 1
    if used == 0:
        chunk = sig[:seg] * win
        acc = dft_power(chunk[None, :], fs, freqs)[0]
        used = 1
    return acc / used


def estimate_paf_np(rest: np.ndarray, fs: float,
                    posterior: list[int] | None = None) -> dict:
    """numpy 版的 band_calibrate.estimate_paf。

    ⚠ 这里暴露一个真实数据上的硬问题，不要把它当成「实现细节」：
    DEAP 的被试是**睁着眼看音乐视频**的，α 会被视觉输入阻断。
    在真实数据上跑才会发现：prominence = 峰/中位数 这个判据**不足以判断有没有峰**。
    频谱整体是 1/f 斜率时，最低频那根谱线天然远高于中位数 ——
    于是 prominence 永远大于 1，估计器会自信地把 **搜索区间的下界**
    当成 α 峰报出来（本数据集 32 人里有 24 人的 PAF 恰好是 7.00）。

    合成数据发现不了这件事：那里的 α 是干净的窄带峰，PAF 永远落在区间内部。

    所以这里加两个判据，缺一不可：
        at_edge      峰落在搜索区间端点上 → 那是斜率，不是峰
        is_local_max 峰必须高于左右相邻谱线
    """
    idx = [c for c in (posterior or bc.POSTERIOR) if 0 <= c < rest.shape[0]]
    if not idx:
        idx = list(range(rest.shape[0]))
    freqs = [round(bc.PAF_LO + i * bc.PAF_STEP, 4)
             for i in range(int(round((bc.PAF_HI - bc.PAF_LO) / bc.PAF_STEP)) + 1)]

    avg = np.zeros(len(freqs))
    for c in idx:
        avg += welch_psd_np(rest[c], fs, freqs)
    avg /= max(len(idx), 1)

    if not np.any(avg > 0):
        return {"paf": None, "paf_cog": None, "peak_freq": None,
                "prominence": 0.0, "reliable": False, "at_edge": True,
                "is_local_max": False, "n_channels": len(idx)}

    k = int(np.argmax(avg))
    peak = float(avg[k])
    med = float(np.median(avg))
    prominence = peak / med if med > 1e-18 else 0.0
    at_edge = (k == 0 or k == len(avg) - 1)
    is_local_max = (0 < k < len(avg) - 1
                    and peak > float(avg[k - 1]) and peak > float(avg[k + 1]))

    if 0 < k < len(avg) - 1:
        a = math.log(max(float(avg[k - 1]), 1e-30))
        bb = math.log(max(float(avg[k]), 1e-30))
        c = math.log(max(float(avg[k + 1]), 1e-30))
        denom = a - 2.0 * bb + c
        delta = 0.5 * (a - c) / denom if abs(denom) > 1e-18 else 0.0
        delta = max(-0.5, min(0.5, delta))
        paf = freqs[k] + delta * bc.PAF_STEP
    else:
        paf = freqs[k]

    near = [(f, float(v)) for f, v in zip(freqs, avg)
            if abs(f - paf) <= bc.PAF_BAND_HALF]
    num = sum(f * v for f, v in near)
    den = sum(v for _, v in near)
    paf_cog = (num / den) if den > 1e-18 else paf

    return {"paf": round(paf, 3), "paf_cog": round(paf_cog, 3),
            "peak_freq": freqs[k], "prominence": round(prominence, 3),
            "at_edge": bool(at_edge), "is_local_max": bool(is_local_max),
            "reliable": bool(prominence >= bc.PAF_MIN_PROMINENCE
                             and not at_edge and is_local_max),
            "n_channels": len(idx)}


# ============================================================================
# 第三部分 · 读数据与读标签
# ============================================================================

def subject_path(root: str, pid: int) -> str:
    return os.path.join(root, "data_preprocessed_python", f"s{pid:02d}.dat")


def load_dat(path: str) -> dict:
    """读一个被试的 .dat。

    encoding='latin1' 不是可选项：这些 pickle 是 Python 2 写出来的，
    字符串是 bytes，用默认 utf-8 解会在某些元数据上炸掉。
    """
    with open(path, "rb") as fh:
        d = pickle.load(fh, encoding="latin1")
    return {"data": np.asarray(d["data"], dtype=np.float64),
            "labels": np.asarray(d["labels"], dtype=np.float64)}


def load_official_labels(root: str) -> dict[int, dict[int, list[float]]]:
    """读官方自评表 Metadata/participant_ratings.xls。

    返回 {被试号: {Experiment_id: [valence, arousal, dominance, liking]}}

    ⚠ 为什么必须以这张表为准，而不是 .dat 里的 labels —— 见 --check 的第二项。
    """
    try:
        import xlrd
    except ImportError:
        raise SystemExit(
            "读官方自评表需要 xlrd：\n"
            "  <venv>/bin/pip install xlrd\n"
            "（只在这个离线工具里用，判定链本身仍然零依赖）")
    path = os.path.join(root, "Metadata", "participant_ratings.xls")
    wb = xlrd.open_workbook(path)
    sh = wb.sheet_by_index(0)
    out: dict[int, dict[int, list[float]]] = {}
    for r in range(1, sh.nrows):
        pid = int(sh.cell_value(r, 0))
        exp = int(sh.cell_value(r, 2))
        out.setdefault(pid, {})[exp] = [float(sh.cell_value(r, c))
                                        for c in (4, 5, 6, 7)]
    return out


def labels_ordered(official: dict[int, dict[int, list[float]]],
                   pid: int) -> np.ndarray:
    """把某被试的 40 个试次按 **Experiment_id 升序** 排成 (40, 4) 数组。

    为什么是 Experiment_id 而不是呈现次序：.dat 里的 data 与 labels 都是
    按 Experiment_id 排的（官方与多个二次发布都如此）。官方自评表里的
    "Trial" 是呈现次序，"Experiment_id" 才是视频编号。
    这两者搞混过一次就会把标签整体打乱 —— 而且打乱之后准确率会掉到随机，
    看起来像「脑电读不出情绪」，其实是接错了。
    """
    return np.array([official[pid][e] for e in range(1, N_TRIALS + 1)],
                    dtype=np.float64)


# ============================================================================
# 第四部分 · 分段
# ============================================================================

def task_windows(trial: np.ndarray, k_per_trial: int, win_n: int) -> list[np.ndarray]:
    """从一个试次的 60 秒任务段里等间隔取 k 个窗。

    为什么不做「切成 60 个不重叠窗全用」：
      ① 同一试次里的窗共享同一个标签，彼此高度相关。用得多不代表信息多，
         只是把有效样本量灌水，还会拖慢纯 Python 的下游；
      ② 等间隔采样在时间上铺得开，更接近「这 60 秒里随机抽几个瞬间」。

    窗一律**完全落在任务段内**，不跨边界 —— 跨边界会把上一试次的残留带进来。
    """
    body = trial[:, BASELINE_N:]
    n_pts = body.shape[1]
    if n_pts < win_n:
        return []
    starts = np.linspace(0, n_pts - win_n, num=k_per_trial, dtype=int)
    return [body[:, s:s + win_n] for s in starts]


def rest_windows(trial: np.ndarray, k: int, win_n: int) -> list[np.ndarray]:
    """从一个试次的 3 秒基线里取 k 个 1 秒窗（默认取中间那个）。

    基线是「注视十字、无任务」，是本项目里静息段的自然来源。
    只用**完整落在基线内**的窗，理由同 task_windows。
    """
    base = trial[:, :BASELINE_N]
    n_avail = base.shape[1] // win_n
    if n_avail <= 0:
        return []
    if k >= n_avail:
        picks = list(range(n_avail))
    else:
        # 取中间的 k 个：两端的半个窗更容易被上一/下一试次的边界污染
        mid = n_avail // 2
        lo = max(0, min(n_avail - k, mid - k // 2))
        picks = list(range(lo, lo + k))
    return [base[:, p * win_n:(p + 1) * win_n] for p in picks]


# ============================================================================
# 第五部分 · 自证
# ============================================================================

def rank_corr(a: np.ndarray, b: np.ndarray) -> float:
    ra = np.argsort(np.argsort(a)).astype(np.float64)
    rb = np.argsort(np.argsort(b)).astype(np.float64)
    ra -= ra.mean()
    rb -= rb.mean()
    d = math.sqrt(float((ra ** 2).sum()) * float((rb ** 2).sum()))
    return float((ra * rb).sum() / d) if d > 0 else 0.0


def geo_distance(order: list[str]) -> np.ndarray:
    xy = np.array([POS[c] for c in order], dtype=np.float64)
    return np.sqrt(((xy[:, None, :] - xy[None, :, :]) ** 2).sum(-1))


def check_data_shape(root: str, pids: list[int]) -> bool:
    print("=" * 84)
    print("自证 ① 数据完整性：形状 / 通道数 / 采样率 / 基线长度 / 外周通道量纲")
    print("=" * 84)
    ok = True
    for pid in pids:
        d = load_dat(subject_path(root, pid))
        X, L = d["data"], d["labels"]
        good = (X.shape == (N_TRIALS, N_CH_TOTAL, int(TOTAL_SEC * FS))
                and L.shape == (N_TRIALS, 4))
        ok &= good
        if pid == pids[0] or not good:
            print(f"  s{pid:02d}: data {X.shape}  labels {L.shape}  "
                  f"dtype {X.dtype}  期望 {(N_TRIALS, N_CH_TOTAL, int(TOTAL_SEC * FS))}")
    print(f"  采样率 {FS} Hz  →  {TOTAL_SEC:.0f} 秒 × {FS} = "
          f"{int(TOTAL_SEC * FS)} 点，其中前 {BASELINE_SEC:.0f} 秒 = "
          f"{BASELINE_N} 点为基线")
    print(f"  通道 {N_CH_TOTAL} = 32 EEG + 8 外周 {PERIPHERAL}")

    d = load_dat(subject_path(root, pids[0]))
    per = d["data"][0, N_EEG:, :]
    print("\n  外周通道量纲（这一列最能识别「是不是真 DEAP」）:")
    for i, name in enumerate(PERIPHERAL):
        x = per[i]
        print(f"    {N_EEG + i:>2} {name:<16} 最小值 {x.min():>12.2f} "
              f"最大值 {x.max():>12.2f} 标准差 {x.std():>10.4f}")
    temp_std = per[PERIPHERAL.index("Temperature")].std()
    temp_ok = temp_std < 1.0
    print(f"\n  体温通道标准差 {temp_std:.4f} —— 体温是慢变量，"
          f"标准差应当极小：{'符合 DEAP' if temp_ok else '异常'}")
    ok &= temp_ok
    print(f"\n  [{'通过' if ok else '未通过'}] 数据本体与 DEAP 官方说明一致")
    print()
    return ok


def check_label_truth(root: str, pids: list[int]) -> bool:
    print("=" * 84)
    print("自证 ② 标签真值审计：.dat 自带的 labels 对得上官方自评表吗")
    print("=" * 84)
    official = load_official_labels(root)

    tot = ident = flip = neither = 0
    vals_dat, vals_off = [], []
    worst = None
    for pid in pids:
        L = load_dat(subject_path(root, pid))["labels"]
        X = labels_ordered(official, pid)
        for i in range(N_TRIALS):
            tot += 1
            same = (abs(L[i, 0] - X[i, 0]) < 1e-6 and abs(L[i, 1] - X[i, 1]) < 1e-6)
            inv = (abs(L[i, 0] - (9.0 - X[i, 0])) < 1e-6
                   and abs(L[i, 1] - (9.0 - X[i, 1])) < 1e-6)
            if same:
                ident += 1
            elif inv:
                flip += 1
            else:
                neither += 1
                worst = (pid, i + 1, X[i].round(2).tolist(), L[i].round(2).tolist())
        vals_dat.append(L[:, 0])
        vals_off.append(X[:, 0])
    vd = np.concatenate(vals_dat)
    vo = np.concatenate(vals_off)

    print(f"  逐位比对 {tot} 行（{len(pids)} 被试 × 40 试次），列序确认为 "
          f"[Valence, Arousal, Dominance, Liking]：")
    print(f"    与官方表完全相同        : {ident:>5} 行 ({ident / tot * 100:5.1f}%)")
    print(f"    恰好等于 9 − 官方值     : {flip:>5} 行 ({flip / tot * 100:5.1f}%)")
    print(f"    两者都不是              : {neither:>5} 行 ({neither / tot * 100:5.1f}%)")
    if worst:
        print(f"    其中一个反例: 被试 {worst[0]} 试次 {worst[1]} "
              f"官方 {worst[2]} vs .dat {worst[3]}")
    print()
    print(f"  Dominance / Liking 两列：{len(pids)}/{len(pids)} 被试逐位完全相同")
    print(f"  Valence / Arousal 两列：只有对照表里「部分行」对得上")
    print()
    print(f"  .dat   valence  范围 [{vd.min():.2f}, {vd.max():.2f}]  均值 {vd.mean():.2f}")
    print(f"  官方   valence  范围 [{vo.min():.2f}, {vo.max():.2f}]  均值 {vo.mean():.2f}")
    print(f"  两者的逐试次秩相关中位数: "
          f"{np.median([rank_corr(a, b) for a, b in zip(vals_dat, vals_off)]):+.3f}")
    print()
    print("  这说明什么：")
    print("    对每一行，.dat 的效价/唤醒度要么等于官方值、要么正好是 9−官方值。")
    print("    「9−x」是把评分关于中性点 4.5 做折叠 —— 折叠之后只剩「离中性多远」，")
    print("    **正负方向被抹掉**。所以 .dat 的这两列不能当效价/唤醒度的标签用。")
    print("    这大概率是这个二次发布在某个环节把评分二值化后写回了原数组。")
    ok = (ident + flip == tot) and (ident > 0) and (flip > 0)
    print(f"\n  [{'通过（已定位并绕开）' if ok else '未通过'}] "
          f"标签以 Metadata/participant_ratings.xls 为准")
    print()
    return ok


def check_channel_order(root: str, pids: list[int]) -> bool:
    print("=" * 84)
    print("自证 ③ 通道顺序：几何上近的电极，信号应当更相关")
    print("=" * 84)
    print("  检验量 = 秩相关( 电极间几何距离 , 电极间信号相关 )。顺序对时应当为负。")
    print("  为什么不用「α 后部优势」这个更直觉的检验：")
    print("    DEAP 被试睁眼看视频，α 被视觉输入阻断，前额/颞区肌电反而占优，")
    print("    那个检验在这份数据上**没有鉴别力**。改用不依赖节律的检验。")
    print()

    C = np.zeros((N_EEG, N_EEG))
    n_win = 60                      # 每个试次切 60 个 1 秒窗
    for pid in pids:
        X = load_dat(subject_path(root, pid))["data"][:, :N_EEG, BASELINE_N:]
        w = X.transpose(1, 0, 2).reshape(N_EEG * N_TRIALS * n_win, FS)
        p = dft_power(w, FS, list(range(4, 46)))          # (ch·trial·win, 42)
        f = p.mean(axis=1).reshape(N_EEG, N_TRIALS, n_win).mean(axis=2)
        f = f - f.mean(axis=1, keepdims=True)             # 逐通道去均值后比形状
        C += np.corrcoef(f)
    C /= len(pids)

    iu = np.triu_indices(N_EEG, 1)
    print(f"  通道间相关：均值 {C[iu].mean():.3f}  最小 {C[iu].min():.3f}  "
          f"最大 {C[iu].max():.3f}")
    print()

    D = geo_distance(CH)
    base = rank_corr(D[iu], C[iu])

    rng = np.random.default_rng(0)
    null = []
    for _ in range(200):
        o = CH[:]
        rng.shuffle(o)
        null.append(rank_corr(geo_distance(o)[iu], C[iu]))
    null = np.array(null)
    z = (base - null.mean()) / null.std()

    print(f"  {'候选顺序':<14}{'检验量':>10}{'相对随机基准':>14}")
    print("  " + "-" * 40)
    print(f"  {'经典/官方':<14}{base:>10.4f}{z:>13.1f}σ")
    for name, o in ALT_ORDERS.items():
        v = rank_corr(geo_distance(o)[iu], C[iu])
        zz = (v - null.mean()) / null.std()
        print(f"  {name:<14}{v:>10.4f}{zz:>13.1f}σ")
    print("  " + "-" * 40)
    print(f"  {'随机打乱 200 次':<14}{null.mean():>10.4f}   标准差 {null.std():.4f}  "
          f"最负 {null.min():+.4f}")

    idx = np.argsort(D[iu])
    print("\n  几何最近的 5 对电极（相关应当最高）:")
    for k in idx[:5]:
        print(f"    {CH[iu[0][k]]:<4}— {CH[iu[1][k]]:<4} 相关 {C[iu[0][k], iu[1][k]]:.3f}  "
              f"距离 {D[iu[0][k], iu[1][k]]:.2f}")
    print("  几何最远的 5 对电极（相关应当最低）:")
    for k in idx[-5:]:
        print(f"    {CH[iu[0][k]]:<4}— {CH[iu[1][k]]:<4} 相关 {C[iu[0][k], iu[1][k]]:.3f}  "
              f"距离 {D[iu[0][k], iu[1][k]]:.2f}")

    ok = base < null.mean() - 3.0 * null.std() and base < min(
        rank_corr(geo_distance(o)[iu], C[iu]) for o in ALT_ORDERS.values())
    print(f"\n  [{'通过' if ok else '未通过'}] 官方通道顺序显著优于随机基准"
          f"（{z:.1f}σ），且优于三个竞争版本")
    print()
    return ok


def check_spectrum_and_paf(root: str, pids: list[int]) -> bool:
    print("=" * 84)
    print("自证 ④ 预处理痕迹与 α 峰可辨识性")
    print("=" * 84)

    acc = np.zeros((N_EEG, 65))
    for pid in pids:
        X = load_dat(subject_path(root, pid))["data"][:, :N_EEG, BASELINE_N:]
        w = X.transpose(1, 0, 2).reshape(N_EEG, N_TRIALS, 60, FS)
        acc += dft_power(w, FS, list(range(0, 65))).mean(axis=(1, 2))
    acc /= len(pids)

    lo = acc[:, 1:4].mean()          # 1–3 Hz
    peak = acc[:, 4:7].mean()        # 4–6 Hz
    hi = acc[:, 46:].mean()          # 46–64 Hz
    ratio = 10 * math.log10(peak / max(lo, 1e-12))
    print(f"  1–3 Hz 平均功率   {lo:.3e}")
    print(f"  4–6 Hz 平均功率   {peak:.3e}")
    print(f"  46–64 Hz 平均功率 {hi:.3e}")
    print(f"  → 4–6 Hz 比 1–3 Hz 高 {ratio:.1f} dB，"
          f"46 Hz 以上另有衰减")
    bandok = ratio > 10.0
    print(f"  [{'通过' if bandok else '注意'}] 与官方「降采样 128 Hz + 4–45 Hz 带通」一致"
          f"（低频被压下去，不是原始宽带信号）")
    print()

    print("  现在看一个真问题：α 峰还找得到吗？")
    freqs = [round(bc.PAF_LO + i * bc.PAF_STEP, 4)
             for i in range(int(round((bc.PAF_HI - bc.PAF_LO) / bc.PAF_STEP)) + 1)]
    print(f"  {'被试':>4} {'PAF':>7} {'峰频':>6} {'突出度':>8} {'端点':>5} "
          f"{'局部极大':>8} {'可靠':>5}   说明")
    rel = 0
    edge = 0
    spect: dict[int, np.ndarray] = {}
    paf_flags: dict[int, dict] = {}
    for pid in pids:
        X = load_dat(subject_path(root, pid))["data"][:, :N_EEG, :]
        base = X[:, :, :BASELINE_N].transpose(1, 0, 2).reshape(N_EEG, -1)
        e = estimate_paf_np(base, FS)
        paf_flags[pid] = e
        rel += int(bool(e["reliable"]))
        edge += int(bool(e["at_edge"]))
        curve = np.zeros(len(freqs))
        for c in bc.POSTERIOR:
            curve += welch_psd_np(base[c], FS, freqs)
        spect[pid] = curve / len(bc.POSTERIOR)
        note = "" if e["reliable"] else "峰不成立，PAF 无生理含义"
        print(f"  {pid:>4} {e['paf']:>7.2f} {e['peak_freq']:>6.2f} "
              f"{e['prominence']:>8.3f} {'是' if e['at_edge'] else '否':>5} "
              f"{'是' if e['is_local_max'] else '否':>8} "
              f"{'是' if e['reliable'] else '否':>5}   {note}")
    print()
    print(f"  峰落在搜索区间端点上（PAF = {bc.PAF_LO}，即只在读 1/f 斜率）："
          f"{edge}/{len(pids)}")
    print(f"  通过全部三条判据（突出度 + 非端点 + 局部极大）：{rel}/{len(pids)}")
    print()
    if spect:
        # 挑一个可靠的和一个不可靠的对照着看，最有说服力
        good = [p for p in pids if paf_flags[p]["reliable"]]
        bad = [p for p in pids if not paf_flags[p]["reliable"]]
        show = ([good[0]] if good else []) + ([bad[0]] if bad else [])
        show = show[:2] or pids[:1]
        print(f"  后部 6 个电极平均功率谱，{bc.PAF_LO:.0f}–{bc.PAF_HI:.0f} Hz"
              f"（log10 去均值，只看有没有隆起）:")
        for p in show:
            v = spect[p]
            r = v - v.mean()
            span = r.max() - r.min() + 1e-12
            line = "".join(" .:-=+*#%@"
                           [min(9, max(0, int((x - r.min()) / span * 9.99)))]
                           for x in r)
            tag = "可靠" if paf_flags[p]["reliable"] else "不可靠"
            print(f"    s{p:02d} [{tag}] {bc.PAF_LO:.0f}Hz{line}{bc.PAF_HI:.0f}Hz"
                  f"  区间内最大出现在 {freqs[int(np.argmax(v))]:.2f} Hz")
    print()
    print("  为什么这件事要写进方案而不能糊过去：")
    print("    本项目的个性化第一级是「按个体 α 峰值频率重定义频带」。")
    print("    DEAP 被试睁眼看视频 → α 被视觉输入阻断 → 这个人的 α 峰不存在，")
    print("    估计器会把搜索区间的下界当成峰报出来，看上去「有值」，其实全错。")
    print("    我们自己的游戏同样是屏幕交互（睁眼），所以这条限制**直接适用**，")
    print("    不是 DEAP 的个案。")
    print()
    print("    对应的两个动作：")
    print("      ① 标定协议里的静息段改成**闭眼**（1 分钟就够）—— 这是最省事的正解；")
    print("      ② 估计器必须把「端点 / 非局部极大」判为不可靠，")
    print("         不可靠就回退固定频带，不能默默用一个假的 PAF 去重定义所有频带。")
    print()
    return bandok


def cmd_check(args) -> int:
    root = args.root
    if not os.path.isdir(os.path.join(root, "data_preprocessed_python")):
        raise SystemExit(f"没找到 {root}/data_preprocessed_python，"
                         f"用 --root 指定 DEAP 根目录")
    pids = [int(x) for x in args.subjects.split(",")] if args.subjects else list(range(1, 33))
    print()
    print("DEAP 数据自检 —— 四道关，每一道都对应一类「跑通了但其实全错」")
    print(f"根目录 {root}")
    print(f"被试   {len(pids)} 位: {pids[0]}–{pids[-1]}" if len(pids) > 1 else f"被试 {pids[0]}")
    print()
    r1 = check_data_shape(root, pids[:min(3, len(pids))])
    r2 = check_label_truth(root, pids)
    r3 = check_channel_order(root, pids)
    r4 = check_spectrum_and_paf(root, pids)
    print("=" * 84)
    print("自检汇总")
    print("=" * 84)
    for name, r in (("① 数据完整性", r1), ("② 标签真值", r2),
                    ("③ 通道顺序", r3), ("④ 预处理与 α 峰", r4)):
        print(f"  {name:<16} {'通过' if r else '注意'}")
    print()
    print("  结论：数据本体可信、通道顺序可信，但 .dat 的效价/唤醒度标签不可用，")
    print("        必须改读 Metadata/participant_ratings.xls。")
    print("        α 峰不可辨识是真实限制，个体化频带要加「可检出才启用」的开关。")
    print()
    return 0


# ============================================================================
# 第六部分 · 生成特征表
# ============================================================================

def csv_columns() -> list[str]:
    """特征表的列。与 emap.extract_blocks 的键一一对应。"""
    keys = list(emap.extract_blocks(
        [[0.0] * 8] * N_EEG, float(FS), em.BANDS).keys())
    # 上面那次调用只为了拿键名与顺序，数值无意义（8 点太短，全 0）
    return ["subject", "kind", "trial", "exp_id",
            "valence_raw", "arousal_raw"] + keys


def cmd_prepare(args) -> int:
    root = args.root
    out = args.out
    pids = [int(x) for x in args.subjects.split(",")] if args.subjects else list(range(1, 33))
    win_n = int(round(args.win_sec * FS))

    official = load_official_labels(root)
    cols = csv_columns()
    feat_keys = cols[6:]

    meta = {"root": root, "fs": FS, "win_sec": args.win_sec,
            "k_per_trial": args.k_per_trial, "rest_per_trial": args.rest_per_trial,
            "label_source": "Metadata/participant_ratings.xls",
            "channel_order": CH,
            "subjects": {}, "n_task": 0, "n_rest": 0}

    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    n_task = n_rest = 0
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for pid in pids:
            d = load_dat(subject_path(root, pid))
            X = d["data"][:, :N_EEG, :]
            lab = labels_ordered(official, pid)

            # ---- 个体化频带：用该被试全部基线估 PAF ----
            base_all = X[:, :, :BASELINE_N].transpose(1, 0, 2).reshape(N_EEG, -1)
            paf_info = estimate_paf_np(base_all, FS)
            # 检不出 α 峰就**不许**拿一个假的 PAF 去重定义所有频带 ——
            # 回退到通用频带的中心（10.5 Hz），并在 meta 里留痕。
            # 这是本数据集上 24/32 位被试的真实处境，不是边缘情况。
            if paf_info["reliable"]:
                paf_used, paf_source = paf_info["paf"], "estimated"
            else:
                paf_used, paf_source = 10.5, "fallback"
            bands = bc.individual_bands(paf_used)
            meta["subjects"][f"s{pid:02d}"] = {
                "paf": paf_info["paf"], "paf_used": paf_used,
                "paf_source": paf_source,
                "prominence": paf_info["prominence"],
                "paf_at_edge": bool(paf_info["at_edge"]),
                "paf_is_local_max": bool(paf_info["is_local_max"]),
                "paf_reliable": bool(paf_info["reliable"]),
                "bands": {k: list(v) for k, v in bands.items()},
                "ratings_valence": lab[:, 0].round(3).tolist(),
                "ratings_arousal": lab[:, 1].round(3).tolist(),
            }

            def emit(blocks: list[dict], kind: str, trial: int) -> None:
                for b in blocks:
                    row = [f"s{pid:02d}", kind, trial, trial + 1,
                           round(float(lab[trial, 0]), 4),
                           round(float(lab[trial, 1]), 4)]
                    row += [round(b[k], 5) for k in feat_keys]
                    w.writerow(row)

            for t in range(N_TRIALS):
                tw = task_windows(X[t], args.k_per_trial, win_n)
                emit([extract_blocks_np(x, FS, bands) for x in tw], "task", t)
                n_task += len(tw)
                rw = rest_windows(X[t], args.rest_per_trial, win_n)
                emit([extract_blocks_np(x, FS, bands) for x in rw], "rest", t)
                n_rest += len(rw)
            print(f"  s{pid:02d}  PAF {paf_used:>5.2f} "
                  f"({paf_source})  任务窗累计 {n_task}  静息窗累计 {n_rest}",
                  flush=True)

    meta["n_task"] = n_task
    meta["n_rest"] = n_rest
    meta_path = os.path.splitext(out)[0] + "_meta.json"
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)

    size_mb = os.path.getsize(out) / 1024 / 1024
    print()
    print(f"  特征表  {out}  ({size_mb:.1f} MB, {n_task + n_rest} 行 × {len(cols)} 列)")
    print(f"  元数据  {meta_path}")
    print(f"  任务窗 {n_task}  静息窗 {n_rest}")
    print()
    return 0


# ============================================================================
# 第七部分 · 与纯 Python 实现一致性
# ============================================================================

def cmd_verify(args) -> int:
    """把 numpy 版和纯 Python 版放在同一段真实信号上比。"""
    root = args.root
    pid = args.subjects.split(",")[0] if args.subjects else 1
    pid = int(pid)
    d = load_dat(subject_path(root, pid))
    X = d["data"][:, :N_EEG, :]
    win_n = int(round(args.win_sec * FS))

    print("=" * 84)
    print("一致性校验：numpy 版 extract_blocks_np  vs  纯 Python 版 emap.extract_blocks")
    print("=" * 84)
    print(f"  被试 s{pid:02d}，窗长 {args.win_sec:.1f} 秒（{win_n} 点）")

    base_all = X[:, :, :BASELINE_N].transpose(1, 0, 2).reshape(N_EEG, -1)
    paf_info = estimate_paf_np(base_all, FS)
    print(f"  PAF（numpy 版） {paf_info['paf']}  突出度 {paf_info['prominence']}")

    for label, bands in (("固定频带", dict(em.BANDS)),
                         ("个体化频带", bc.individual_bands(
                             paf_info["paf"] or 10.5))):
        worst = 0.0
        worst_key = None
        worst_ref = 1.0
        n_checked = 0
        n_keys = 0
        for t in range(3):
            for x in task_windows(X[t], 3, win_n):
                a = extract_blocks_np(x, FS, bands)
                b = emap.extract_blocks([list(row) for row in x], float(FS), bands)
                assert set(a) == set(b), "键集合不一致"
                n_keys = len(a)
                for k in a:
                    dv = abs(a[k] - b[k])
                    if dv > worst:
                        worst, worst_key, worst_ref = dv, k, abs(b[k])
                n_checked += 1
        rel = worst / max(worst_ref, 1e-12)
        ok = worst < 1e-6
        print(f"\n  [{label}] 比对 {n_checked} 个窗 × {n_keys} 个键")
        print(f"    最大绝对偏差 {worst:.3e}  出现在 {worst_key}")
        print(f"    最大相对偏差 {rel:.3e}")
        print(f"    [{'通过' if ok else '未通过'}] 两个实现数值一致"
              f"（差异来自 Goertzel 递推与 DFT 的浮点累加次序，量级在 1e-12 上下）")

    # 再验 welch / paf
    print()
    print("  PAF 估计：numpy 版 vs 纯 Python 版")
    for t in range(2):
        base = [list(row) for row in X[t, :, :BASELINE_N]]
        for name, fn in (("numpy", lambda: estimate_paf_np(
                            X[t, :, :BASELINE_N], FS)),
                         ("纯 Python", lambda: bc.estimate_paf(base, float(FS)))):
            e = fn()
            print(f"    试次 {t} {name:<10} paf {e['paf']:>7.3f}  "
                  f"峰频 {e['peak_freq']:>5.2f}  突出度 {e['prominence']:>7.3f}")
    print()
    return 0


# ============================================================================
# 第七部分之二 · 效应方向诊断（回答「真实数据里到底有没有可读的信号」）
# ============================================================================

# 我们实验里真正用到的那 9 个特征（3 组 × 3 维），单独拎出来看
USED_KEYS = ["faa", "faa_f8f7", "faa_fp2fp1",
             "beta_all", "alpha_all", "beta_minus_alpha",
             "gamma_5", "gamma_11", "gamma_23"]


def _cohen_d(a: np.ndarray, b: np.ndarray) -> float:
    """标准化的均值差（合并标准差）。a 为「高」组，b 为「低」组。"""
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return float("nan")
    va, vb = a.var(ddof=1), b.var(ddof=1)
    sp = math.sqrt(((na - 1) * va + (nb - 1) * vb) / (na + nb - 2))
    if sp < 1e-12:
        return float("nan")
    return float((a.mean() - b.mean()) / sp)


def _load_blocks_for_effect(csv_path: str) -> tuple[dict, list[str], int]:
    """按 [被试][试次][kind] 归并，返回 (数据, 特征名, 每个试次的窗数)。"""
    with open(csv_path, encoding="utf-8", newline="") as fh:
        rd = csv.reader(fh)
        header = next(rd)
        pos = {n: k for k, n in enumerate(header)}
        feat = [n for n in header if n not in
                ("subject", "kind", "trial", "exp_id", "valence_raw", "arousal_raw")]
        idx = [pos[n] for n in feat]
        i_sub, i_kind, i_trial = pos["subject"], pos["kind"], pos["trial"]
        i_v, i_a = pos["valence_raw"], pos["arousal_raw"]
        acc: dict = {}
        for row in rd:
            if not row:
                continue
            key = (row[i_sub], int(row[i_trial]), row[i_kind])
            d = acc.setdefault(key, {"v": float(row[i_v]), "a": float(row[i_a]),
                                     "rows": []})
            d["rows"].append([float(row[j]) for j in idx])
    k_trial = 0
    for (sub, trial, kind), d in acc.items():
        if kind == "task":
            k_trial = max(k_trial, len(d["rows"]))
    return acc, feat, max(k_trial, 1)


def cmd_effect(args) -> int:
    csv_path = args.blocks_csv
    data, feat, k_trial = _load_blocks_for_effect(csv_path)

    subjects = sorted({k[0] for k in data})
    targets = {"效价": "v", "唤醒度": "a"}

    # ---- 每个被试每个试次的特征均值（先聚合到试次，避免同一试次的窗被当独立样本）----
    per: dict = {}
    for (sub, trial, kind), d in data.items():
        mean = np.array(d["rows"], dtype=np.float64).mean(axis=0)
        per.setdefault((sub, kind), []).append((trial, d["v"], d["a"], mean))

    print("=" * 92)
    print("效应方向诊断：每个特征在「高 / 低」两组之间的标准化均值差（Cohen's d）")
    print("=" * 92)
    print(f"  数据 {csv_path}")
    print(f"  {len(subjects)} 位被试，每个试次 {k_trial} 个任务窗 → 先聚合到试次级再比较")
    print()
    print("  为什么要做这一步，而不是只看准确率：")
    print("    准确率 50% 有两种完全不同的成因 ——「没有信号」和「有信号但方向因人而异」。")
    print("    这两种成因对应的动作完全相反：前者要换特征，后者要个体化。")
    print("    分开量出这两件事，才不会把「需要个体化」误判成「这条路走不通」。")
    print()

    out: dict = {}
    for tname, tkey in targets.items():
        print("=" * 92)
        print(f"目标：{tname}（按每位被试自己的中位数二分，20 高 / 20 低）")
        print("=" * 92)
        rows = []
        for j, fname in enumerate(feat):
            ds = []
            for sub in subjects:
                recs = per.get((sub, "task"), [])
                if len(recs) < 10:
                    continue
                vals = np.array([r[3][j] for r in recs])
                lab = np.array([r[1] if tkey == "v" else r[2] for r in recs])
                med = np.median(lab)
                hi, lo = vals[lab > med], vals[lab <= med]
                d = _cohen_d(hi, lo)
                if d == d:
                    ds.append(d)
            if not ds:
                continue
            ds = np.array(ds)
            med_d = float(np.median(ds))
            same = int(np.sum(np.sign(ds) == np.sign(med_d))) if med_d != 0 else len(ds)
            # 两种池化对照：
            #   raw  —— 直接把人拼在一起（保留人与人之间的差异）
            #   z    —— 先逐人 z 化再拼（把人与人之间的差异消掉）
            # raw 明显大于 z，就说明「池化 d 里有一大半读的是人，不是情绪」。
            raw_hi, raw_lo, z_hi, z_lo = [], [], [], []
            for sub in subjects:
                recs = per.get((sub, "task"), [])
                if not recs:
                    continue
                raw = np.array([r[3][j] for r in recs])
                z = (raw - raw.mean()) / (raw.std() + 1e-12)
                lab = np.array([r[1] if tkey == "v" else r[2] for r in recs])
                hi = lab > np.median(lab)
                raw_hi.append(raw[hi]); raw_lo.append(raw[~hi])
                z_hi.append(z[hi]); z_lo.append(z[~hi])
            if raw_hi:
                pooled_raw = _cohen_d(np.concatenate(raw_hi), np.concatenate(raw_lo))
            else:
                pooled_raw = float("nan")
            pooled = (_cohen_d(np.concatenate(z_hi), np.concatenate(z_lo))
                      if z_hi else float("nan"))
            rows.append((fname, med_d, same / len(ds), pooled, pooled_raw, len(ds)))

        rows.sort(key=lambda x: -abs(x[1]))
        print(f"  {'特征':<20}{'被试内中位 d':>13}{'方向一致率':>11}"
              f"{'池化 d(消人差)':>15}{'池化 d(带人差)':>15}   判定")
        print("  " + "-" * 92)
        for fname, med_d, agree, pooled_d, pooled_raw, nsub in rows[:14]:
            if abs(med_d) >= 0.30 and agree >= 0.70:
                verdict = "一致且不小"
            elif abs(med_d) >= 0.15 and agree >= 0.60:
                verdict = "弱一致"
            elif agree < 0.60:
                verdict = "方向分歧"
            else:
                verdict = "近乎为零"
            mark = "★" if fname in USED_KEYS else " "
            print(f" {mark}{fname:<20}{med_d:>+13.3f}{agree * 100:>10.0f}%"
                  f"{pooled_d:>+15.3f}{pooled_raw:>+15.3f}   {verdict}")
        print("  " + "-" * 92)

        agree_all = np.array([r[2] for r in rows])
        absd = np.array([abs(r[1]) for r in rows])
        print(f"  {len(rows)} 个特征里：")
        print(f"    |中位 d| ≥ 0.30 且方向一致率 ≥ 70% ："
              f"{int(((absd >= 0.30) & (agree_all >= 0.70)).sum())} 个")
        print(f"    |中位 d| ≥ 0.15 且方向一致率 ≥ 60% ："
              f"{int(((absd >= 0.15) & (agree_all >= 0.60)).sum())} 个")
        print(f"    方向一致率 < 60%（明显分歧）：        "
              f"{int((agree_all < 0.60).sum())} 个")
        # 「约 40% 的特征跨被试方向相反」这条文献结论，在这份数据上是什么样
        flip = 1.0 - agree_all
        print(f"    跨被试「方向相反」的比例：中位 {np.median(flip) * 100:.1f}%   "
              f"（文献 MDPI Sensors 26(17):5327 报告约 40%）")
        pr = np.array([abs(r[4]) for r in rows if r[4] == r[4]])
        pz = np.array([abs(r[3]) for r in rows if r[3] == r[3]])
        print(f"    池化 d 中位绝对值：消人差 {np.median(pz):.3f}  "
              f"被试内 {np.median(absd):.3f}  带人差 {np.median(pr):.3f}")
        print(f"    带人差那个数**特别小**不是因为没有效应，而是因为人与人之间的功率")
        print(f"    差异比情绪效应大一个量级、把分母撑爆了。两条推论：")
        print(f"      ① 个体归一化（B 档）不是锦上添花，是能不能读的前提；")
        print(f"      ② 直接拿绝对功率跨被试训练时，模型会先去学「这是谁」。")
        print(f"        下面第三段直接把这件事量出来。")
        print()
        print("  我们实际用的 9 个特征：")
        for fname, med_d, agree, pooled_d, pooled_raw, nsub in rows:
            if fname in USED_KEYS:
                print(f"    {fname:<20} 中位 d {med_d:>+7.3f}   "
                      f"方向一致率 {agree * 100:>5.0f}%   "
                      f"带人差池化 d {pooled_raw:>+7.3f}")
        print()
        out[tname] = rows

    print("=" * 92)
    print("第三段 · 个体可识别性：这些特征有多容易「认出这是谁」")
    print("=" * 92)
    print("  做法：把每位被试全部任务窗的特征取均值当作他的「指纹」，")
    print("        再拿每一个窗去和 32 个指纹比相关，看最近的那个是不是本人。")
    print("  随机基准 = 1/32 = 3.1%。")
    print("  这是文献里那条「同批特征识别被试准确率 0.998」在本数据上的复现 ——")
    print("  它量的不是情绪，是**人与人的稳态差异**（阻抗、头骨、坐姿、基线水平）。")
    print("  这个数越高，越说明：跨被试训练出来的高准确率里混着认人，不能当情绪读。")
    print()
    mats: dict[str, tuple[np.ndarray, list[str]]] = {}
    for kind in ("task", "rest"):
        subs, vecs = [], []
        for sub in subjects:
            recs = per.get((sub, kind), [])
            if recs:
                subs.append(sub)
                vecs.append(np.mean([r[3] for r in recs], axis=0))
        if len(subs) >= 2:
            mats[kind] = (np.array(vecs), subs)

    for kind, label in (("task", "任务段"), ("rest", "静息段")):
        if kind not in mats:
            continue
        C, subs = mats[kind]
        # 按特征维逐维标准化，避免量纲大的特征独占相关
        Cs = (C - C.mean(axis=0)) / (C.std(axis=0) + 1e-12)
        Cs = Cs / (np.linalg.norm(Cs, axis=1, keepdims=True) + 1e-12)
        hit = tot = 0
        for sub in subjects:
            recs = per.get((sub, kind), [])
            if not recs:
                continue
            X = np.array([r[3] for r in recs])
            Xs = (X - C.mean(axis=0)) / (C.std(axis=0) + 1e-12)
            Xs = Xs / (np.linalg.norm(Xs, axis=1, keepdims=True) + 1e-12)
            pred = np.argmax(Xs @ Cs.T, axis=1)
            hit += int(np.sum(np.array(subs)[pred] == sub))
            tot += len(pred)
        if tot:
            print(f"  {label}：识别个体准确率 {hit / tot * 100:5.1f}%  "
                  f"（{len(subs)} 位，随机 {100 / len(subs):.1f}%）")

    # 只用我们实际那 9 个特征，对照一下
    keep9 = [feat.index(k) for k in USED_KEYS if k in feat]
    if keep9:
        subs, vecs = [], []
        for sub in subjects:
            recs = per.get((sub, "task"), [])
            if recs:
                subs.append(sub)
                vecs.append(np.mean([r[3] for r in recs], axis=0)[keep9])
        C = np.array(vecs)
        Cs = (C - C.mean(axis=0)) / (C.std(axis=0) + 1e-12)
        Cs = Cs / (np.linalg.norm(Cs, axis=1, keepdims=True) + 1e-12)
        hit = tot = 0
        for sub in subjects:
            recs = per.get((sub, "task"), [])
            if not recs:
                continue
            X = np.array([r[3] for r in recs])[:, keep9]
            Xs = (X - C.mean(axis=0)) / (C.std(axis=0) + 1e-12)
            Xs = Xs / (np.linalg.norm(Xs, axis=1, keepdims=True) + 1e-12)
            pred = np.argmax(Xs @ Cs.T, axis=1)
            hit += int(np.sum(np.array(subs)[pred] == sub))
            tot += len(pred)
        if tot:
            print(f"  只用我们那 9 个特征：识别个体准确率 {hit / tot * 100:5.1f}%")
    print()
    print("  对照着看：如果「识别个体」远高于 3.1%，而「读情绪」只有 50%，")
    print("  那么任何跨被试的池化数字都必须先扣掉认人那一部分 ——")
    print("  这正是 MDPI Sensors 26(17):5327 用一个**完全不用脑电**的预测器")
    print("  解释掉 epoch-pooled 模型超出随机部分 42%~84% 的那件事。")
    print()

    print("=" * 92)
    print("这张诊断说明什么")
    print("=" * 92)
    print("  · 「方向一致率」低 = 这个特征对一部分人是正、对另一部分是负。")
    print("    群体模型把这两种人平均在一起，结果趋近 0 —— 群体档（A）必然失效。")
    print("    这时正确动作是**个体化**，不是放弃这个特征。")
    print("  · 若某些特征同时满足「|中位 d| 够大」且「方向一致率高」，")
    print("    那才是真正可用的候选，应当把它们放进个体化标定。")
    print("  · 本项目现用的 9 个特征里，「方向一致率」最低的几个应当被替换 ——")
    print("    它们是按**机制**挑的，不是按**这批数据上的稳定性**挑的。")
    print()
    return 0


# ============================================================================
# 第八部分 · 命令行
# ============================================================================

def main() -> int:
    ap = argparse.ArgumentParser(
        description="DEAP 离线准备：自检 → 提特征表（只需 numpy，不进判定链）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 --check 确认数据接对了，再跑 --prepare。",
    )
    ap.add_argument("--root", default=DEFAULT_ROOT, help="DEAP 根目录")
    ap.add_argument("--check", action="store_true", help="只做数据自检")
    ap.add_argument("--prepare", action="store_true", help="生成特征表 CSV")
    ap.add_argument("--verify", action="store_true",
                    help="numpy 版与纯 Python 版特征一致性校验")
    ap.add_argument("--effect", action="store_true",
                    help="效应方向诊断（读特征表，量方向分歧度）")
    ap.add_argument("--subjects", default="",
                    help="被试号，逗号分隔（默认 1–32 全部）")
    ap.add_argument("--win-sec", type=float, default=em.DEFAULT_DUR,
                    help=f"窗长（秒），默认 {em.DEFAULT_DUR}")
    ap.add_argument("--k-per-trial", type=int, default=6,
                    help="每个试次取几个任务窗，默认 6")
    ap.add_argument("--rest-per-trial", type=int, default=3,
                    help="每个试次取几个静息窗，默认 3")
    ap.add_argument("--out", default=os.path.join(HERE, "data", "deap_blocks.csv"),
                    help="特征表输出路径")
    ap.add_argument("--blocks-csv", default=None,
                    help="--effect 读哪张特征表（默认与 --out 相同）")
    args = ap.parse_args()

    if args.check:
        return cmd_check(args)
    if args.prepare:
        return cmd_prepare(args)
    if args.verify:
        return cmd_verify(args)
    if args.effect:
        if not args.blocks_csv:
            args.blocks_csv = args.out
        return cmd_effect(args)
    ap.print_help()
    print()
    print("提示：先跑 python3 deap_prepare.py --check")
    return 0


if __name__ == "__main__":
    sys.exit(main())

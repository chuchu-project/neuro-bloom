"""本地快回路：信号 → 状态标签 + 置信度 + 趋势。

三条原则（对应 ADR-02 / ADR-06）：
  1. 状态判定在本地完成，大模型只接收结构化结果，原始波形不出本地
  2. 每位使用者有自己的基线（在线缓慢校准），不用群体统一阈值
  3. 输出必须带置信度，置信度低时上层不发起干预

⚠️ 这里的判定阈值是【演示用的占位桩】。
   真实项目里，这一步换成项目14 的离线解码输出（频段功率 / CCA 分类），
   阈值用个体标定数据来定。本文件的价值是：界定"信号怎么变成标签"的接口形状。
"""

from __future__ import annotations

import random
import statistics
from dataclasses import dataclass

import config


@dataclass
class Reading:
    """一次采样：α 与 β 的功率（相对值即可，本层不关心绝对标定）。"""
    alpha: float
    beta: float


class SimulatedSignalSource:
    """演示用模拟信号源。

    它按 40 秒一个周期在三类情境间切换，制造"状态变化"以便触发大模型调用。
    换成回放数据或真实设备时，只需替换 read() 方法，其余代码一行不改。
    """

    PROFILES = {
        "relax": (18.0, 6.0),
        "focus": (12.0, 10.0),
        "anxiety": (6.0, 18.0),
    }

    def __init__(self, seed: int = 20261013, switch_every: int = 40, bias: float = 0.0):
        """
        seed         随机种子，同一种子每次跑出的数据完全一样（可复现）
        switch_every 每多少个采样点换一次情境
        bias         整体状态偏移：>0 偏向放松（α 升、β 降），<0 偏向焦虑，0 为中性。
                     用来造"某段时间状态整体变差"的历史数据，取值范围建议 [-0.6, 0.6]。
        """
        self.rng = random.Random(seed)
        self.switch_every = switch_every
        self.bias = max(-0.8, min(0.8, bias))
        self.t = 0.0
        self.phase = "relax"

    def read(self) -> Reading:
        self.t += 1.0
        if int(self.t) % self.switch_every == 0:
            self.phase = self.rng.choice(list(self.PROFILES))
        base_alpha, base_beta = self.PROFILES[self.phase]
        # bias 同时抬高 α、压低 β（或反之），从而整体拉高/拉低 α/β 比
        alpha = max(0.1, base_alpha * (1 + self.bias) + self.rng.gauss(0, 0.9))
        beta = max(0.1, base_beta * (1 - self.bias) + self.rng.gauss(0, 1.0))
        return Reading(alpha=round(alpha, 3), beta=round(beta, 3))


class StateEstimator:
    """把 α/β 比翻译成"标签 + 置信度 + 趋势"，并在线维护个体基线。"""

    # 相对基线的偏离分界（演示例：z = (ratio - baseline) / baseline）
    RELAX_Z = 0.35
    ANXIETY_Z = -0.45

    def __init__(self, baseline_ratio: float = config.BASELINE_INIT_RATIO, prior_samples: int = 0):
        """
        baseline_ratio 起始基线（从库里读上一次的值，实现跨天累积）
        prior_samples  此前**累计**已完成的校准次数（从库里读）。
                       注意这是累计值：若只记本次运行的次数，每次运行都会把
                       历史校准记录覆写成 0，答辩时想说"已校准 N 次"就没数了。
        """
        self.baseline = baseline_ratio
        self.samples = prior_samples
        self.window: list[float] = []

    # ---- 个体化基线（ADR-06）：只在状态稳定、置信度高、【且接近中性】时才更新
    #      为什么加"接近中性"这一条：基线是"这个人的中性参考点"，
    #      如果放松时刻也拿去更新基线，基线会被慢慢抬到放松水平，
    #      之后真正的放松状态就会被误判成中性 —— 这是个体化基线最常见的坑。
    def _maybe_update_baseline(self, ratio: float, confidence: float, z: float) -> None:
        if confidence < 0.70 or abs(z) > self.RELAX_Z or len(self.window) < 5:
            return
        if statistics.pstdev(self.window[-5:]) > 0.5:
            return
        self.samples += 1
        self.baseline = (1 - config.BASELINE_ALPHA) * self.baseline + config.BASELINE_ALPHA * ratio

    def _trend(self) -> str:
        if len(self.window) < 10:
            return "数据积累中"
        recent = statistics.fmean(self.window[-5:])
        before = statistics.fmean(self.window[-10:-5])
        delta = recent - before
        if delta > 0.15:
            return "向放松方向移动"
        if delta < -0.15:
            return "向紧张方向移动"
        return "基本持平"

    def estimate(self, reading: Reading) -> dict:
        ratio = reading.alpha / max(reading.beta, 1e-6)
        z = (ratio - self.baseline) / max(0.30, self.baseline)

        if z >= self.RELAX_Z:
            label, margin = "relax", z - self.RELAX_Z
        elif z >= self.ANXIETY_Z:
            label, margin = "focus", min(z - self.ANXIETY_Z, self.RELAX_Z - z)
        else:
            label, margin = "anxiety", self.ANXIETY_Z - z

        confidence = max(0.30, min(0.95, 0.55 + margin * 0.8))

        self.window.append(ratio)
        self.window = self.window[-20:]
        trend = self._trend()
        self._maybe_update_baseline(ratio, confidence, z)

        return {
            "label": label,
            "confidence": round(confidence, 3),
            "alpha": reading.alpha,
            "beta": reading.beta,
            "ratio": round(ratio, 3),
            "baseline": round(self.baseline, 3),
            "z_dev": round(z, 3),
            "trend": trend,
        }

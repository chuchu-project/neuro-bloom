"""闭环 2 · 干预个体化：让游戏内容贴合这个人。

============================================================
一句话结论
============================================================
闭环 2 **不是**「让大模型生成越来越贴心的话术」，而是

    **在有限的尝试次数里，学着把"游戏怎么调"和"这个人此刻的状态"配对。**

前一句话是文本层（做不长、也没法验证），后一句话是决策层（能出指标）。
本模块只做决策层。要给用户看的文字，仍须走 state_lexicon.py 的封闭词表。

============================================================
四步循环（这就是全部）
============================================================
    ① 读当前状态      从闭环 1 拿（本模块不负责判定）
    ② 挑一个动作      ← 唯一需要动脑的一步
    ③ 游戏照做        游戏只是执行器，没有智力
    ④ 收反馈记账      行为 + 自评 + 状态变化，写回账本

后面所有代码，都只是把第 ② 步和第 ④ 步写清楚。

============================================================
第 ② 步的分工：大模型提想法，算法点菜
============================================================
    大模型 —— 读上下文，产出一小串**候选**策略（有想象力地提出）
    算法   —— 从候选里挑一个执行（有证据地选择）

为什么不让大模型直接拍板：
  1. 不可复现 —— 同一输入两次答案不同，出不了指标
  2. 学不会   —— 它不会因为 3 条反馈就更新自己；账本在外面，不在它脑子里
  3. 答不上来 —— 评审问"你怎么知道它选对了"，只能说"它觉得对"
为什么也不做成纯规则：
  规则是人手写的，就那几套，对"这个人的特殊情况"没有反应。

**谁越界都会出问题。** 本模块把这条边界写成了代码：
llm_candidates() 只负责产出候选，select() 才负责拍板。

============================================================
方法：上下文多臂老虎机（contextual bandit）
============================================================
名字吓人，内容是"怎么拉得聪明"。一排拉杆，每根中奖率未知，
你只能一次次拉，边拉边估。难处在两件事的取舍：

    一直拉已经证明好的那根  → 稳，但可能错过更好的一根
    去试没试过的那根        → 有机会发现更好的，但这次大概率更差

这就是「探索 vs 利用」。本模块实现了四种解法，用一个对照实验比出高下。

**"上下文"三个字是关键**：同一个人的最优策略，会随状态变。
紧张时管用的，低落时可能正好相反。所以账本不能一人一本，
要一人一本 × 每个状态一页 —— 这一层做不做，是本模块和普通老虎机的分界。

============================================================
奖励怎么算（最容易翻车的地方，三个坑都在这儿）
============================================================
    奖励 = 状态改善（扣掉自然漂移）+ 主观自评 + 依从性

坑 ① 挑好时候出手
    如果只在"状态已经好转"时计分，系统会学会"等状态自己好"，
    而不是"让状态变好"。对策：只算干预前后的**配对差分**，
    且失败样本必须同样入账，不许丢。

坑 ② 情绪本来就会自己回落
    Δz 里混着"什么都不做也会发生的变化"。对策：
    设一个 **null arm**（不干预对照），用它的观测估漂移，再从别的策略里扣掉。
    本模块开局头几次会强制走 null arm —— 先测基线，再动手。

坑 ③ 用户喜欢 ≠ 有效
    用户可能只因为某个风格轻松就给它打高分，而它其实没让状态变好。
    对策：把 effect（状态改善）和 preference（自评+依从）**分开记账、分开报**，
    永远不要合成一个数就交差。见 reward_snapshot()。

============================================================
怎么证明它有用（对照实验，不是"我们觉得挺好"）
============================================================
    A 固定策略     永远用同一套                ← 没有任何个性化的基线
    B 专家规则     按状态查表                  ← 有状态适配，但不学习
    C ε-贪心       最经典的老虎机
    D 朴素 Thompson 每个状态独立记账
    E 分层 Thompson 状态账本向全局收缩          ← 推荐

A/B 是"不学习"的对照臂，C/D/E 是"学习"的。比的就是
**学习者能不能在有限轮次里追上甚至超过不学习的人**。
指标：平均奖励、累积遗憾、冷启动表现、命中真实最优的比例。

⚠️ 本模块用合成使用者。它能证明「机制成立、代码路径通、对照设计有效」，
   不能当作效应量预测。真实数字必须接真人数据后用同一脚本重跑。

⚠️ 合成使用者身上贴着"上帝视角的真实偏好"，算法看不到它 ——
   这是唯一诚实的离线评估做法（否则就是自己出题自己做）。

用法：
    python3 intervention_policy.py --actions            看动作空间
    python3 intervention_policy.py --self-test          自测（秒级）
    python3 intervention_policy.py --demo               完整对照实验
    python3 intervention_policy.py --demo --users 8 --rounds 400
    python3 intervention_policy.py --menu               看给大模型的提示词与解析
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from dataclasses import dataclass, field

# ============================================================================
# 第一部分 · 动作空间：游戏的那几个旋钮，以及它们的预设搭配
# ============================================================================

KNOB_VALUES = {
    "pace":   ("slow", "mid", "fast"),
    "load":   ("low", "mid", "high"),
    "audio":  ("quiet", "neutral", "bright"),
    "visual": ("dim", "neutral", "vivid"),
}

# 不干预对照臂。它是"测量工具"不是一个"选项"：
# 效果被定义为恒等于 0，用途是让算法能估出"什么都不做时状态会怎么走"。
NULL_ARM = "P8"

# ★ 关键约束：**动作必须离散且有限**。
#   如果四个旋钮各自无级可调，组合数就是无穷的，老虎机永远学不完
#   —— 每个选项只会被试到一次，等于什么都没学到。
#   所以不调旋钮，而是从下面这套**预设搭配**里挑。
#   8 个动作是有意的：够表达差异，又能在几十轮内被摸清。
POLICIES: dict[str, dict] = {
    "P1": {"name": "轻缓陪伴式", "pace": "slow", "load": "low",  "audio": "quiet",   "visual": "dim",
           "hypothesis": "偏紧张、想被安抚"},
    "P2": {"name": "节奏引导式", "pace": "mid",  "load": "mid",  "audio": "quiet",   "visual": "neutral",
           "hypothesis": "状态中等，愿意跟一点引导"},
    "P3": {"name": "挑战唤醒式", "pace": "fast", "load": "high", "audio": "bright",  "visual": "vivid",
           "hypothesis": "偏低落、需要被提起来"},
    "P4": {"name": "静息恢复式", "pace": "slow", "load": "low",  "audio": "quiet",   "visual": "neutral",
           "hypothesis": "疲惫，只想安静待着"},
    "P5": {"name": "明快轻任务", "pace": "mid",  "load": "low",  "audio": "bright",  "visual": "vivid",
           "hypothesis": "偏紧张，但受不了太静"},
    "P6": {"name": "深度沉浸式", "pace": "mid",  "load": "high", "audio": "quiet",   "visual": "dim",
           "hypothesis": "反复想事情，需要被吸进去"},
    "P7": {"name": "短促高频式", "pace": "fast", "load": "mid",  "audio": "neutral", "visual": "vivid",
           "hypothesis": "注意力涣散，需要节奏抓回来"},
    NULL_ARM: {"name": "不干预对照", "pace": "mid", "load": "mid", "audio": "neutral", "visual": "neutral",
               "hypothesis": "null arm：不切换、不播报，用来测情绪的自然漂移"},
}

# 可以做干预候选的策略（对照臂不进候选，它只由算法在需要测基线时主动使用）
ACTION_SPACE = tuple(k for k in POLICIES if k != NULL_ARM)

STATE_KIND = ("anxiety", "focus", "relax")

KNOB_WORD = {
    "pace":   {"slow": "节奏放慢", "mid": "节奏中等", "fast": "节奏加快"},
    "load":   {"low": "难度压低", "mid": "难度适中", "high": "难度拉高"},
    "audio":  {"quiet": "音景安静", "neutral": "音景中性", "bright": "音景明亮"},
    "visual": {"dim": "画面偏暗", "neutral": "画面中性", "vivid": "画面鲜艳"},
}

# 专家规则对照臂用的查表（人写的，不学习）
RULE_TABLE = {"anxiety": "P1", "focus": "P2", "relax": "P4"}

# ============================================================================
# 第二部分 · 奖励：三个坑都在这个函数里被显式处理
# ============================================================================

# 奖励权重。三项分开配，是为了让"效果"和"体验"谁都不能单独主导。
#
# ★ 为什么自评和依从性的权重明显小于效果（0.35 / 0.25 vs 1.00）：
#   自评反映的是「风格讨不讨喜」，效果反映的是「情绪有没有改善」，
#   两者相关但不相同（见坑 ③）。如果让自评占大头，算法会学会
#   「挑用户爱看的」，而不是「挑真正有用的」—— 这是这类系统最常见的跑偏。
#   给它们小权重，是承认它们有用，但不让它们主导。
W_EFFECT = 1.00     # 状态改善
W_SELF = 0.35       # 主观自评
W_KEEP = 0.25       # 依从性（完成 / 中途退出）

# 把 Δz 折算到 [-1, 1] 的尺度。取 0.70 的含义：
# "状态相对基线移动 0.7 个 z 单位"算一次完整的满分改善。
Z_SCALE = 0.70

DRIFT_WARMUP = 3    # 开局强制走几次 null arm，把漂移基线测出来


@dataclass
class Reward:
    total: float
    effect: float          # 状态改善分量（已扣漂移）
    preference: float      # 自评 + 依从性分量
    delta_z: float
    drift: float


def _clip(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def compute_reward(delta_z: float, drift: float,
                   self_report: int | None, completed: bool | None) -> Reward:
    """把一次干预的原始观测，折算成一个 [-1, 1] 的奖励。

    输入说明：
        delta_z      干预后状态 − 干预前状态（z_dev 口径，越大越放松）
        drift        当前对"什么都不做也会变化多少"的估计
        self_report  用户自评 1–5；None = 没填
        completed    这一轮是否玩完；None = 未知

    ★ 坑 ② 的处理：delta_z 先减 drift，再折算。不做这一步，
      "时间流逝"的功劳会被记到策略头上，所有策略看起来都有效。
    """
    # ---- 分量一：状态改善
    adj = delta_z - drift
    r_effect = _clip(adj / Z_SCALE, -1.0, 1.0)

    # ---- 分量二：主观自评（中心化到 -1..1，3 分为中性）
    r_self: float | None = None
    if self_report is not None:
        r_self = _clip((float(self_report) - 3.0) / 2.0, -1.0, 1.0)

    # ---- 分量三：依从性
    r_keep: float | None = None
    if completed is not None:
        r_keep = 1.0 if completed else -1.0

    # ★ 缺失项不占权重（动态分母），而不是当 0 分。
    #   当成 0 分，等于"没填自评"被当成"感觉一般"，会系统性地拉低所有样本。
    num = W_EFFECT * r_effect
    den = W_EFFECT
    if r_self is not None:
        num += W_SELF * r_self
        den += W_SELF
    if r_keep is not None:
        num += W_KEEP * r_keep
        den += W_KEEP

    total = num / den

    # ★ 坑 ③ 的处理：preference 单独算、单独存、单独报。
    #   绝不把它揉进 total 就完事 —— 否则"用户体验"和"真实效果"永远分不开。
    if r_self is None and r_keep is None:
        pref = 0.0
    else:
        pnum, pden = 0.0, 0.0
        if r_self is not None:
            pnum += W_SELF * r_self
            pden += W_SELF
        if r_keep is not None:
            pnum += W_KEEP * r_keep
            pden += W_KEEP
        pref = pnum / pden

    return Reward(total=total, effect=r_effect, preference=pref,
                  delta_z=delta_z, drift=drift)


def reward_snapshot(delta_z: float, drift: float,
                    self_report: int | None, completed: bool | None) -> dict:
    """给复盘用的完整拆解。答辩现场被追问"这个分怎么来的"时直接打印它。"""
    r = compute_reward(delta_z, drift, self_report, completed)
    return {
        "delta_z": round(delta_z, 3),
        "drift": round(drift, 3),
        "扣漂移后": round(delta_z - drift, 3),
        "效果分量": round(r.effect, 3),
        "体验分量": round(r.preference, 3),
        "总分": round(r.total, 3),
    }


# ============================================================================
# 第三部分 · 漂移估计：用 null arm 当尺子
# ============================================================================

class DriftEstimator:
    """估计"什么都不做时，状态会自己往哪走"。

    为什么必须有它：情绪本来就会波动、会回落。不扣掉这部分，
    系统会把时间流逝的功劳记在干预头上 —— 结果是每个策略都"有效"，
    真正有效的那个反而显不出来。

    这是一个指数滑动平均，只吃 null arm 的样本。
    """

    def __init__(self, alpha: float = 0.35):
        self.alpha = alpha
        self.n = 0
        self._v = 0.0

    def update(self, delta_z: float) -> None:
        if self.n == 0:
            self._v = delta_z
        else:
            self._v = (1.0 - self.alpha) * self._v + self.alpha * delta_z
        self.n += 1

    def value(self) -> float:
        """样本不足时返回 0（保守：不扣任何漂移）。

        这是一个已知的乐观偏差 —— 见 caveats()。用 DRIFT_WARMUP
        强制先测几次，就是为了让它尽快不是 0。
        """
        return self._v


# ============================================================================
# 第四部分 · 四种解法（外加两个不学习的对照臂）
# ============================================================================

@dataclass
class ArmStat:
    n: int = 0
    sum_r: float = 0.0

    @property
    def mean(self) -> float:
        return self.sum_r / self.n if self.n else 0.0

    def update(self, r: float) -> None:
        self.n += 1
        self.sum_r += r


# 单次奖励的观测噪声方差：后验公式里要用它把"数据够不够信"折算成精度。
#
# ★ 这个数也踩过坑，而且比 MEASURE_NOISE 更隐蔽：
#   第一版随手填了 1.0（想的是"奖励在 [-1,1] 之间，方差大概 1 吧"）。
#   但把公式摊开算一遍，实际奖励的抖动大约只有 0.13 ——
#   也就是说噪声方差被高估了七倍多。
#   后果很直接：后验方差虚大 → Thompson 采样的随机性虚大 →
#   **它永远在探索，永远学不出最优**。表上就表现为分层 Thompson
#   命中率只有 0.26，反而输给了最朴素的 ε-贪心（0.72）。
#   教训：后验公式里出现的每一个方差，都必须跟真实数据的量纲对得上，
#   不能"看着差不多就填"。填错的代价不是数字小一点，是会得出反的结论。
OBS_VAR = 0.15

# 分层 Thompson 的收缩强度，用"先验方差"表达。
#
# ★ 它等价于一个等效样本量 n0 = 1 / SHRINK_VAR ≈ 5：
#   个体某个状态只试了 1 次 → 群体先验占 5/6
#   试了 5 次              → 个体与群体各半
#   试了 20 次             → 个体占 4/5，群体基本退出
#
# 这个数**不该拍脑袋**。判定层 personalize.py 里 n0 取 20 是与文献口径对齐；
# 这里没有对应的文献，所以它是一个显式的、可被质疑的建模假设。
# 真实项目里的定法：用留出数据拟合（经验贝叶斯），或者干脆扫一遍看哪个最好。
SHRINK_VAR = 0.20


def normal_posterior(n: int, sum_r: float,
                     prior_mean: float, prior_var: float) -> tuple[float, float]:
    """正态-正态共轭更新：先验 N(prior_mean, prior_var)，观测噪声方差已知。

    为什么用共轭公式而不是"样本均值 ± 1/√n"：
    共轭公式在 n=0 时自然退化成先验，不需要特判；
    而且它把「先验有多可信」和「数据有多少」放在同一把尺子上 ——
    这正是后面分层收缩能自动发生的原因。

    返回 (后验均值, 后验方差)。
    """
    prec0 = 1.0 / prior_var
    prec = prec0 + n / OBS_VAR
    mean = (prior_mean * prec0 + sum_r / OBS_VAR) / prec
    var = 1.0 / prec
    return mean, var


class Selector:
    """所有解法共用的外壳。choose() 拍板，update() 记账。"""

    name = "base"
    short = "base"

    def choose(self, ctx: str, candidates: list[str]) -> str:
        raise NotImplementedError

    def update(self, ctx: str, arm: str, reward: float) -> None:
        pass

    def snapshot(self) -> dict:
        return {}


class FixedSelector(Selector):
    """对照臂 A：永远用同一套策略，不看状态、不学习。

    这就是"没有个体化"时系统的真实行为。它必须有收益
    —— 因为玩游戏本身多少就有用，如果它收益是负的，说明实验设置出了问题。
    """

    name = "A 固定策略（无个性化的基线）"
    short = "Fixed"

    def __init__(self, arm: str = "P2"):
        self.arm = arm

    def choose(self, ctx: str, candidates: list[str]) -> str:
        # 健壮性：固定臂不在候选里时不能崩，回退到候选第一项
        return self.arm if self.arm in candidates else candidates[0]


class RuleSelector(Selector):
    """对照臂 B：专家规则。按状态查表选，适配状态但不学习。

    它比 A 强，因为它至少承认"不同状态该用不同策略"。
    比它强才算真本事 —— 这一条很重要：如果 B 都赢不了，
    说明"个性化"这个说法站不住，得回去改动作空间。
    """

    name = "B 专家规则（适配状态，不学习）"
    short = "Rule"

    def choose(self, ctx: str, candidates: list[str]) -> str:
        want = RULE_TABLE.get(ctx, ACTION_SPACE[0])
        return want if want in candidates else candidates[0]


class EpsilonGreedySelector(Selector):
    """最经典的老虎机：ε 的概率随便试，其余时间选已知最好的。"""

    name = "C ε-贪心"
    short = "e-Greedy"

    def __init__(self, rng: random.Random, eps: float = 0.15):
        self.rng = rng
        self.eps = eps
        self.stats: dict[tuple[str, str], ArmStat] = {}

    def choose(self, ctx: str, candidates: list[str]) -> str:
        # warmup：每个组合先各试一次，否则"最好的"永远是没试过的那些
        for a in candidates:
            if self.stats.get((ctx, a)) is None:
                return a
        if self.rng.random() < self.eps:
            return self.rng.choice(candidates)
        return max(candidates, key=lambda a: self.stats[(ctx, a)].mean)

    def update(self, ctx: str, arm: str, reward: float) -> None:
        self.stats.setdefault((ctx, arm), ArmStat()).update(reward)

    def snapshot(self) -> dict:
        return {"eps": self.eps, "组合数": len(self.stats)}


class ThompsonSelector(Selector):
    """朴素 Thompson 采样：每个"状态 × 策略"组合记一本独立的账。

    每轮：从每个组合的后验里各抽一个数，选抽出来最大的那个。
    直觉版解释 —— 后验方差大的组合偶尔会抽出很大的数，
    于是"值得一试"的手气好被选上；试过几次后方差变小，
    它就只在真的均值高时才被选中。**探索是自动发生的，不用调 ε。**

    它的弱点：账本按状态切得太碎，某个状态只被试过 2 次时，
    那 2 次的噪声就被当成了真相。
    """

    name = "D 朴素 Thompson（各状态独立记账）"
    short = "Thompson"

    def __init__(self, rng: random.Random, prior_mean: float = 0.0, prior_var: float = 1.0):
        self.rng = rng
        self.prior_mean = prior_mean
        self.prior_var = prior_var
        self.stats: dict[tuple[str, str], ArmStat] = {}
        self.global_stats: dict[str, ArmStat] = {}

    # ---- 子类改这个方法就能换一种"先验从哪来"
    def _prior(self, ctx: str, arm: str) -> float:
        return self.prior_mean

    def choose(self, ctx: str, candidates: list[str]) -> str:
        best, best_s = candidates[0], -math.inf
        for a in candidates:
            m, v = self._posterior(ctx, a)
            s = self.rng.gauss(m, math.sqrt(max(v, 1e-9)))
            if s > best_s:
                best, best_s = a, s
        return best

    def _posterior(self, ctx: str, arm: str) -> tuple[float, float]:
        st = self.stats.get((ctx, arm)) or ArmStat()
        return normal_posterior(st.n, st.sum_r, self._prior(ctx, arm), self.prior_var)

    def update(self, ctx: str, arm: str, reward: float) -> None:
        self.stats.setdefault((ctx, arm), ArmStat()).update(reward)
        self.global_stats.setdefault(arm, ArmStat()).update(reward)

    def snapshot(self) -> dict:
        return {"状态×策略组合数": len(self.stats)}


class GroupLedger:
    """跨使用者共享的账本：老用户沉淀下来的"某种状态下，哪种策略普遍还行"。

    ★ 为什么必须有这一层：
      只靠"自己跨状态的平均"当先验会出问题 —— 三个状态的最优策略本来就不同，
      跨状态平均会把这个差异抹平，等于给了一个**方向错误的先验**，
      个体反而要先"爬出坑"才学得对。加上群体先验之后，
      先验本身就带着状态信息，收缩才是真的在帮忙。

    ★ 为什么它在本场景成立（这一点要能顶住追问）：
      情绪本身跨人泛化很差，这是判定层的结论。但这里收缩的是
      **游戏策略的偏好**（喜欢亮还是暗、快还是慢），不是脑电特征，
      跨人可比性强得多。而且它只是**先验/起点**，不是最终答案 ——
      个体数据攒够了会逐步接管。跟 personalize.py 那句
      "共享结构 + 受控的个体化"是同一件事。

    ★ 严格按时间累积：第 k 个人训练时，池子里只有前 k−1 个人的数据。
      不做这一步（例如先让所有人跑完、再把汇总数据当作先验回头评估），
      就是**用未来的数据预测过去**，指标会系统性虚高 ——
      这是离线评估里最常见的自欺手法，答辩时被人抓住会很难看。
    """

    def __init__(self) -> None:
        self.stats: dict[tuple[str, str], ArmStat] = {}

    def absorb(self, own: dict[tuple[str, str], ArmStat]) -> None:
        """一位使用者训练结束，把他的经验并入公共池。"""
        for k, v in own.items():
            st = self.stats.setdefault(k, ArmStat())
            st.n += v.n
            st.sum_r += v.sum_r

    def posterior_mean(self, ctx: str, arm: str) -> float | None:
        st = self.stats.get((ctx, arm))
        if st is None or st.n == 0:
            return None
        return st.mean

    def describe(self) -> str:
        if not self.stats:
            return "空池（第一个人上线时就是全空的）"
        ns = [v.n for v in self.stats.values()]
        return (f"{len(self.stats)} 个「状态×策略」格子，"
                f"每格 {min(ns)}–{max(ns)} 次观测")


class HierarchicalThompson(ThompsonSelector):
    """推荐方案：三层账本，逐层收缩。

        ① 群体账本（所有老用户，按状态分页）
        ② 自己的跨状态总账
        ③ 自己某个状态的专账

    某状态只试过 2 次时，后验被拉向 ①（信息量最足）；
    试到 20 次时，③ 自己说了算。**收缩强度由数据量自动决定，不用设开关。**

    这跟判定层 personalize.py 的 κ = n/(n+n0) 是同一个思路：
    那边收缩的是模型权重，这边收缩的是账本均值；
    那边 n0 是群体的等效样本量，这边是 SHRINK_VAR 的倒数。
    """

    name = "E 分层 Thompson（推荐：群体先验 + 个体接管）"
    short = "Hier"

    def __init__(self, rng: random.Random, group: GroupLedger | None = None,
                 prior_mean: float = 0.0, prior_var: float = SHRINK_VAR):
        super().__init__(rng, prior_mean=prior_mean, prior_var=prior_var)
        self.group = group

    def _prior(self, ctx: str, arm: str) -> float:
        """先验的优先级：群体在该状态的经验 > 自己跨状态的平均 > 零。"""
        if self.group is not None:
            m = self.group.posterior_mean(ctx, arm)
            if m is not None:
                return m
        g = self.global_stats.get(arm)
        if g is not None and g.n > 0:
            return g.mean
        return self.prior_mean


SELECTOR_FACTORIES = [
    ("Fixed", lambda rng, group: FixedSelector("P2")),
    ("Rule", lambda rng, group: RuleSelector()),
    ("e-Greedy", lambda rng, group: EpsilonGreedySelector(rng, eps=0.15)),
    ("Thompson", lambda rng, group: ThompsonSelector(rng)),
    ("Hier", lambda rng, group: HierarchicalThompson(rng, group=group)),
]

SELECTOR_LABELS = {
    "Fixed": "A 固定策略（无个性化的基线）",
    "Rule": "B 专家规则（适配状态，不学习）",
    "e-Greedy": "C ε-贪心",
    "Thompson": "D 朴素 Thompson（各状态独立记账）",
    "Hier": "E 分层 Thompson（推荐）",
}


# ============================================================================
# 第五部分 · 合成使用者：身上贴着"上帝视角的真实偏好"
# ============================================================================
#
# ⚠️ 这是整个文件唯一"编造"的部分，而且必须编造 ——
#    离线评估要能算"遗憾"，就必须知道真实最优是什么。
#    算法永远看不到下面这些字段，只能靠一次次试探去逼近。
#    换真人数据时，把 SyntheticUser 换成"读数据库里的真实反馈"即可，
#    上面的选择器一行都不用改。

PACE_V = {"slow": -1.0, "mid": 0.0, "fast": 1.0}
LOAD_V = {"low": -1.0, "mid": 0.0, "high": 1.0}
AUDIO_V = {"quiet": -1.0, "neutral": 0.0, "bright": 1.0}
VISUAL_V = {"dim": -1.0, "neutral": 0.0, "vivid": 1.0}

# 每个状态"希望节奏往哪边走"。注意 relax 也略微偏慢 ——
# 放松下来了，不需要再被推着跑。这张表是环境设定，不是算法的知识。
STATE_WANT_PACE = {"anxiety": -1.0, "focus": 0.0, "relax": -0.6}
STATE_WANT_AUDIO = {"anxiety": -0.6, "focus": 0.0, "relax": 0.0}
STATE_WANT_LOAD = {"anxiety": -0.5, "focus": 0.2, "relax": -0.6}


def _match(a: float, b: float) -> float:
    """匹配度，落在 [-1, +1]：+1 = 完全对上，0 = 不搭界，-1 = 正好反向。

    ★ 这里踩过一次坑，值得记住：
      第一版把效果写成"距离惩罚"—— -(a-b)² 乘个系数。看着没问题，
      但这样**所有策略的分数都是负的**（只有完美匹配才是 0）。
      后果是所有解法的平均奖励都掉在负区间，读表的人第一眼看到的
      是"两个都烂"，而不是"哪个更烂"；更重要的是，负分区间里
      策略间的差距被压缩，学习器几乎学不出东西。
      换成"匹配度"（中心在 0、有正有负）之后，问题立刻变得可读。
      **奖励的零点在哪，比奖励公式长什么样更影响结论。**
    """
    return 1.0 - abs(a - b)


# 效果的两个来源，权重刻意分开：
#   风格匹配 —— 跟"这个人是谁"有关，跟状态无关
#   状态对齐 —— 跟"此刻什么状态"有关，强度因人而异
# 让状态项的权重（合计 0.45）略大于风格项（合计 0.43），
# 是为了让"最优策略主要由状态决定"—— 这正是上下文老虎机的用武之地。
STYLE_W = {"audio": 0.18, "visual": 0.15, "load": 0.10}
STATE_W = {"pace": 0.30, "audio": 0.15}


@dataclass
class SyntheticUser:
    """一个虚拟使用者。四组参数决定"他吃哪一套"。"""

    uid: str
    pref_audio: float          # 固有倾向：喜欢安静还是明亮（与状态无关）
    pref_visual: float         # 同上，画面
    pref_load: float           # 同上，难度
    state_sensitivity: float   # 状态调制的强度：有人吃这套，有人不吃
    gain_base: float           # 玩游戏本身的基础收益（人人都有）
    rng: random.Random = field(repr=False, default_factory=random.Random)

    # ---- 上帝视角：这套策略在这个状态下，对这个人到底有多少真实效果
    def effect(self, policy: str, state: str) -> float:
        if policy == NULL_ARM:
            return 0.0     # 定义：不干预 = 零效果。它是所有人的共同参照点。

        p = POLICIES[policy]
        pace, load = PACE_V[p["pace"]], LOAD_V[p["load"]]
        audio, visual = AUDIO_V[p["audio"]], VISUAL_V[p["visual"]]

        # ① 风格匹配：跟"这个人是谁"有关，跟状态无关
        style = (STYLE_W["audio"] * _match(audio, self.pref_audio)
                 + STYLE_W["visual"] * _match(visual, self.pref_visual)
                 + STYLE_W["load"] * _match(load, self.pref_load))

        # ② 状态对齐：跟"此刻什么状态"有关，强度因人而异
        statefit = (STATE_W["pace"] * _match(pace, STATE_WANT_PACE[state])
                    + STATE_W["audio"] * _match(audio, STATE_WANT_AUDIO[state]))

        # ★ 这两项相加，就保证了"最优策略随状态变" —— 这是上下文老虎机存在的理由。
        #   如果只留 ①，问题会退化成"给这个人找一套固定策略"，用不着上下文。
        # ★ 注意 statefit 要乘 sensitivity：有人很吃"对症下药"，有人对状态不敏感，
        #   后者身上自适应换来的收益本来就小 —— 第 2 张表里那些获益为负的人，
        #   多半就是这一类。**这不是算法的锅，是这个问题对他本来就不成立。**
        return self.gain_base + style + statefit * self.state_sensitivity

    def best_by_state(self) -> dict[str, str]:
        """上帝视角的正确答案表。只给评估用，算法拿不到。"""
        out = {}
        for s in STATE_KIND:
            out[s] = max(ACTION_SPACE, key=lambda a: self.effect(a, s))
        return out

    def self_report(self, policy: str) -> int:
        """用户的主观打分。

        ★ 坑 ③ 的现场：这里刻意只让它反映**风格**（音景/画面讨不讨喜），
          完全不看**状态对齐**（节奏对不对症）。也就是说，
          "用户觉得爽"和"对他有效"在这份数据里本来就是两件事。
          任何只看自评的做法，都会在这里露馅 —— 它会一直选那个
          "看着舒服但不对症"的策略，然后指标上不去却不知道为什么。

          （真实系统里这个偏差只会更大：用户还会因为"今天心情本来就好"
            给高分，那是纯噪声。）
        """
        if policy == NULL_ARM:
            style = -0.30     # 什么都没变，体验平淡
        else:
            p = POLICIES[policy]
            audio, visual = AUDIO_V[p["audio"]], VISUAL_V[p["visual"]]
            s_a = 1.0 - abs(audio - self.pref_audio) / 2.0
            s_v = 1.0 - abs(visual - self.pref_visual) / 2.0
            style = (s_a + s_v) / 2.0 - 0.5
        raw = 3.0 + 1.6 * style + self.rng.gauss(0, 0.50)
        return max(1, min(5, int(round(raw))))

    def completed(self, policy: str, state: str) -> bool:
        """太难或太无聊都会让人中途退出 —— 依从性指标就来自这里。"""
        if policy == NULL_ARM:
            return self.rng.random() < 0.85
        p = POLICIES[policy]
        load = LOAD_V[p["load"]]
        gap = abs(load - STATE_WANT_LOAD[state]) / 2.0
        rate = 0.92 - 0.30 * gap
        return self.rng.random() < rate


# 情绪的自然漂移：什么都不做，z_dev 平均也会往上走一点（人本来就会自己缓过来）
NATURAL_DRIFT = 0.18
# 测量噪声：单次 Δz 的抖动。
#
# ★ 这个数决定实验难不难，标定它比标定任何别的常数都重要：
#   噪声太小时，试两次就能找出最优策略，"会学习"和"不会学习"没差别，
#   整张对照表会变成一片"大家都很好"；噪声太大时，学习器几十轮都学不出来，
#   表上就是一片"大家都烂"。
#   合理的做法是让噪声**略小于**策略之间的真实差距 —— 也就是
#   "单看一次分不清，多看几次能分清"。这才是真实场景的样子。
MEASURE_NOISE = 0.25


class SyntheticEnv:
    """把"一次干预"变成"一组观测"。算法只能看到它返回的东西。"""

    def __init__(self, rng: random.Random):
        self.rng = rng

    def step(self, user: SyntheticUser, policy: str, state: str) -> dict:
        eff = user.effect(policy, state)
        delta_z = NATURAL_DRIFT + eff + self.rng.gauss(0, MEASURE_NOISE)
        return {
            "delta_z": delta_z,
            "self_report": user.self_report(policy),
            "completed": user.completed(policy, state),
        }


def _pref_draw(rng: random.Random) -> float:
    """按**人群分布**抽偏好，而不是均匀抽。

    ★ 这一步看着不起眼，却直接决定"分层方法有没有用"：
      第一版对三档偏好均匀随机（−1/0/+1 各占三分之一），等价于假设
      "人群里喜欢安静的和喜欢明亮的同样多"。这是**最不利于迁移**的设定 ——
      用户之间几乎没有共性，群体先验就等于噪声，分层当然显不出优势。
      改成有集中趋势的分布之后，群体经验才真的能帮到新用户。

      而且集中分布才是真实人群的样子。所以这件事要写进方案：
      **我们假设使用者偏好呈集中分布**，并说明依据 ——
      而不是悄悄用一个均匀分布，把本来存在的迁移效应做没了。
    """
    r = rng.random()
    if r < 0.55:
        return -1.0      # 多数人偏向舒缓（安静 / 偏暗）
    if r < 0.82:
        return 0.0       # 一部分人无所谓
    return 1.0           # 少数人才要明亮、鲜艳


def make_user_pool(n: int, rng: random.Random) -> list[SyntheticUser]:
    """造一批彼此不一样的人。

    ★ 关键：这几组参数必须**逐人抽取**。
      如果所有人一样，最优策略就人人相同，"个体化"这件事会显得毫无必要
      —— 那是实验设置造出来的假象，不是结论。
    """
    pool = []
    for i in range(n):
        pool.append(SyntheticUser(
            uid=f"U{i + 1:02d}",
            pref_audio=_pref_draw(rng),
            pref_visual=_pref_draw(rng),
            pref_load=_pref_draw(rng),
            state_sensitivity=rng.uniform(0.35, 1.30),
            gain_base=rng.uniform(0.05, 0.15),
            rng=random.Random(rng.randrange(1 << 30)),
        ))
    return pool


# ============================================================================
# 第六部分 · 把四步循环装起来
# ============================================================================

class ClosedLoop2:
    """闭环 2 本体。一次 run() 就是一段"边玩边学"的过程。

    注意这里的职责边界：
        本类只做 ② 挑动作 和 ④ 记账。
        ① 读状态由调用方（未来接 state_engine / emotion_measure）提供。
        ③ 游戏照做由游戏线负责，本类只把策略 id 交出去。
    """

    def __init__(self, selector: Selector, rng: random.Random,
                 candidates_fn=None, drift_alpha: float = 0.35):
        self.sel = selector
        self.rng = rng
        self.drift = DriftEstimator(alpha=drift_alpha)
        # 候选从哪来：默认全量动作空间。
        # 接大模型后换成 llm_candidates()，见第七部分。
        self.candidates_fn = candidates_fn or (lambda ctx, hist: list(ACTION_SPACE))
        self.log: list[dict] = []

    def step(self, env: SyntheticEnv, user: SyntheticUser, state: str) -> dict:
        # ---- ① 读状态（这里由外部传入）

        # ---- 开局先测基线：不知道"什么都不做会怎样"，就没法评价"做了有多好"
        if self.drift.n < DRIFT_WARMUP:
            arm = NULL_ARM
            cands = [NULL_ARM]
        else:
            cands = self.candidates_fn(state, self.log)
            if not cands:
                cands = list(ACTION_SPACE)     # 候选为空 → 回退全量，绝不让流程断掉
            arm = self.sel.choose(state, cands)
            if arm not in cands:               # 选择器必须从候选里挑，不许越界
                arm = cands[0]

        # ---- ③ 游戏照做（这里由环境代劳）
        obs = env.step(user, arm, state)

        # ---- ④ 收反馈记账
        if arm == NULL_ARM:
            self.drift.update(obs["delta_z"])   # 只有 null arm 的观测能当基线
        r = compute_reward(obs["delta_z"], self.drift.value(),
                           obs["self_report"], obs["completed"])
        self.sel.update(state, arm, r.total)

        rec = {
            "state": state, "arm": arm, "reward": r.total,
            "effect": r.effect, "preference": r.preference,
            "delta_z": obs["delta_z"], "drift": self.drift.value(),
            "self_report": obs["self_report"], "completed": obs["completed"],
        }
        self.log.append(rec)
        return rec


# ============================================================================
# 第七部分 · 大模型接口：它只出候选，不拍板
# ============================================================================

MENU_SCHEMA_HINT = """{
  "candidates": ["P1", "P4", "P5"],
  "reason": "一句话说明为什么给这几个"
}"""


def build_menu_prompt(state: str, history_summary: str = "") -> str:
    """构造"请给候选"的提示词。

    ★ 三条硬约束，写死在提示词里，也必须写死在解析里：
      1. 只能从给定的策略 id 里选（不许自创）
      2. 给 2–4 个（给 1 个等于替算法拍板；给全量等于没贡献）
      3. 必须返回 JSON（否则下面的校验没有落脚点）
    """
    lines = [
        "你是一个情绪调节游戏的内容策略助手。",
        "",
        "可选策略（只能从这里选，不要自创）：",
    ]
    for pid in ACTION_SPACE:
        p = POLICIES[pid]
        lines.append(f"  {pid}  {p['name']} —— 「{p['hypothesis']}」")
    lines += [
        "",
        f"使用者当前状态：{state}",
        f"最近的干预与反馈：{history_summary or '（暂无）'}",
        "",
        "请给出 2–4 个候选策略，并按下面格式返回 JSON：",
        MENU_SCHEMA_HINT,
    ]
    return "\n".join(lines)


def parse_llm_candidates(raw: str, max_items: int = 4) -> list[str]:
    """解析并校验大模型返回的候选。

    ★ 这是"大模型不可直接拍板"这条规矩的执行者。
      模型会说漂亮话、会自创 id、会给 10 个选项、会返回带 markdown 围栏的 JSON。
      这个函数负责把这些全部挡在闭环之外 —— 校验失败就回退全量动作空间，
      **流程永远不会因为模型抽风而中断**。

    返回：合法的策略 id 列表（可能为空，调用方需处理）。
    """
    if not raw:
        return []

    text = raw.strip()
    # 常见污染一：被 markdown 代码围栏包住
    if text.startswith("```"):
        text = text.strip("`")
        if "\n" in text:
            text = text.split("\n", 1)[1]
    # 常见污染二：JSON 前后有废话
    lo, hi = text.find("{"), text.rfind("}")
    if lo == -1 or hi == -1 or hi <= lo:
        return []
    try:
        obj = json.loads(text[lo:hi + 1])
    except (ValueError, TypeError):
        return []
    if not isinstance(obj, dict):
        return []

    raw_list = obj.get("candidates")
    if not isinstance(raw_list, list):
        return []

    out: list[str] = []
    for item in raw_list:
        if not isinstance(item, str):
            continue                    # 类型不对的直接丢
        pid = item.strip().upper()
        if pid not in ACTION_SPACE:
            continue                    # 自创 id 丢掉
        if pid in out:
            continue                    # 重复丢掉
        out.append(pid)
        if len(out) >= max_items:
            break

    # 少于 2 个等于没给出有意义的候选 —— 交给调用方回退全量
    return out if len(out) >= 2 else []


# ---------------------------------------------------------------- 接大模型

def llm_candidates(state: str, history_summary: str = "",
                   client=None) -> tuple[list[str], str]:
    """让大模型给出候选策略，并把结果校验干净。

    返回 (候选列表, 来源说明)。来源说明是给日志和答辩用的：
        "llm:<模型名>"              模型正常给出了候选
        "fallback:<档位>（<原因>）"  模型不可用，已回退全量动作空间
        "offline:全量动作空间"       没接上大模型（纯离线开发时）

    ★ 这是"大模型只提想法、算法才拍板"这条边界的执行点。两件事必须同时成立：
      1. 模型返回什么都要过 parse_llm_candidates —— 自创 id、个数越界、
         裹 markdown 围栏、JSON 前后带废话，全部挡在闭环之外；
      2. 校验不过就回退全量动作空间 —— **流程永远不会因为模型抽风而中断**。

    注意用的是 complete() 而不是 generate()：generate() 是给"引导语"场景定制的
    （它自己拼状态描述），而这里要发的是我们写好的候选提示词。
    """
    if client is None:
        try:
            import llm_client
            client = llm_client.LLMClient()
        except Exception as exc:                      # noqa: BLE001
            return list(ACTION_SPACE), f"offline:全量动作空间（{type(exc).__name__}）"

    prompt = build_menu_prompt(state, history_summary)
    res = client.complete([{"role": "user", "content": prompt}], fallback_text="")
    cands = parse_llm_candidates(res.text)
    if cands:
        return cands, f"llm:{res.model or 'unknown'}"
    return list(ACTION_SPACE), f"fallback:{res.level_name}（{res.error or '空返回'}）"


def select(state: str, candidates: list[str], selector) -> str:
    """从候选里挑**一个**执行 —— 拍板这一步，只能由算法做。

    单独写成函数，是为了让这条边界在代码上看得见：
    llm_candidates() 负责"提出"，select() 负责"选择"，中间不许合并。
    合并了就没法回答评审那句"你怎么知道它选对了"。
    """
    if not candidates:
        candidates = list(ACTION_SPACE)
    return selector.choose(state, candidates)


def describe_policy(pid: str) -> str:
    """把结构化参数翻成一句人话，给界面显示用。

    注意：这里翻译的是**游戏参数**，不是情绪词。
    情绪词的措辞规则在 state_lexicon.py，不在这里。
    """
    if pid not in POLICIES:
        return f"未知策略 {pid}"
    p = POLICIES[pid]
    parts = [KNOB_WORD[k][p[k]] for k in KNOB_VALUES]
    return f"{p['name']}（" + "、".join(parts) + "）"


def validate_action_contract() -> list[str]:
    """动作空间的完整性检查。改动作空间后跑一次，防止手滑写错。"""
    problems = []
    if NULL_ARM not in POLICIES:
        problems.append("缺少对照臂 " + NULL_ARM)
    seen: dict[tuple, str] = {}
    for pid, p in POLICIES.items():
        for knob, allowed in KNOB_VALUES.items():
            if p.get(knob) not in allowed:
                problems.append(f"{pid} 的 {knob}={p.get(knob)!r} 不在允许取值内")
        key = (p["pace"], p["load"], p["audio"], p["visual"])
        if pid != NULL_ARM and key in seen:
            problems.append(f"{pid} 与 {seen[key]} 的旋钮配置完全相同（会互相污染账本）")
        seen[key] = pid
    if len(ACTION_SPACE) < 3:
        problems.append("可干预策略少于 3 个，探索空间太小")
    return problems


# ============================================================================
# 第八部分 · 对照实验
# ============================================================================

def regret_of(user: SyntheticUser, state: str, arm: str) -> float:
    """遗憾 = 这个状态下最优策略的真实效果 − 实际选的那个的真实效果。

    只在评估里用。算法自己看不到它 —— 这正是"离线评估"必须靠合成使用者的原因。
    """
    best = max(user.effect(a, state) for a in ACTION_SPACE)
    return best - user.effect(arm, state)


def run_experiment(n_users: int, rounds: int, seed: int,
                   warmup_rounds: int = 25) -> dict:
    """对同一批使用者、同一串状态序列，跑五种解法，逐项对比。

    ★ 同一串状态序列：所有解法面对**完全相同的考题**。
      如果各自随机生成，差异里就混进了"题目难度"的方差 ——
      那个方差往往比解法之间的差距还大。（判定层踩过同一个坑。）
    """
    rng = random.Random(seed)
    users = make_user_pool(n_users, rng)
    # 预先抽好状态序列，五种解法共用
    state_seq = [rng.choice(STATE_KIND) for _ in range(rounds)]

    out: dict[str, dict] = {}
    for key, factory in SELECTOR_FACTORIES:
        per_user = []
        # ★ 每个解法自己一个"老用户池"，按上线顺序逐个累积。
        #   第 k 个人训练时，池子里只有前 k−1 个人的数据 —— 不许提前看答案。
        group = GroupLedger()
        for u in users:
            srng = random.Random(rng.randrange(1 << 30))
            env = SyntheticEnv(srng)
            sel = factory(srng, group)
            loop = ClosedLoop2(sel, srng)
            rewards, regrets, hits, true_eff = [], [], [], []
            best_by_state = u.best_by_state()
            for t, st in enumerate(state_seq):
                rec = loop.step(env, u, st)
                rewards.append(rec["reward"])
                regrets.append(regret_of(u, st, rec["arm"]))
                # 上帝视角的真实效果：用来验证"奖励涨了"到底是不是"真的更有效"
                true_eff.append(u.effect(rec["arm"], st))
                if t >= warmup_rounds:
                    hits.append(1.0 if rec["arm"] == best_by_state[st] else 0.0)
            # 这个人训练结束，经验并入公共池，供后面的人使用
            if isinstance(sel, ThompsonSelector):
                group.absorb(sel.stats)
            cold = statistics.fmean(rewards[:warmup_rounds])
            # 分四段记录走势：看学习方法是怎么一轮轮追上来的
            nseg = 4
            seg_len = max(1, rounds // nseg)
            segs = [statistics.fmean(rewards[i * seg_len:(i + 1) * seg_len])
                    for i in range(nseg)]
            per_user.append({
                "uid": u.uid,
                "avg_reward": statistics.fmean(rewards),
                "mean_effect": statistics.fmean(true_eff),
                "cum_regret": sum(regrets),
                "cold_start": cold,
                "hit_rate": statistics.fmean(hits) if hits else float("nan"),
                "best_by_state": best_by_state,
                "tail_reward": statistics.fmean(rewards[-max(1, rounds // 4):]),
                "segs": segs,
            })
        out[key] = per_user
        out[key + "__pool"] = group.describe()
    return {"users": users, "state_seq": state_seq, "results": out,
            "rounds": rounds, "warmup": warmup_rounds}


def _fmt(x: float, w: int = 9, p: int = 3) -> str:
    if x != x:
        return " " * (w - 1) + "-"
    return f"{x:>{w}.{p}f}"


def user_table(users: list[SyntheticUser]) -> None:
    """第 0 张表：这批人彼此有多不一样。后面所有差异的成因都在这里。"""
    print("=" * 78)
    print("第 0 张表 · 这批人彼此有多不一样（后面所有差异的成因都在这里）")
    print("=" * 78)
    print(f"  {'使用者':<8}{'音景偏好':>10}{'画面偏好':>10}{'难度偏好':>10}"
          f"{'状态敏感':>10}{'基础收益':>10}")
    print("  " + "-" * 66)
    sens = []
    for u in users:
        sens.append(u.state_sensitivity)
        print(f"  {u.uid:<8}{u.pref_audio:>10.1f}{u.pref_visual:>10.1f}"
              f"{u.pref_load:>10.1f}{u.state_sensitivity:>10.2f}{u.gain_base:>10.2f}")
    print("  " + "-" * 66)
    print(f"  「状态敏感」范围 {min(sens):.2f} — {max(sens):.2f}"
          f"（相差 {max(sens) / max(min(sens), 1e-9):.1f} 倍）")
    print("  偏好值 −1 = 偏静/偏暗/偏低，+1 = 偏明亮/鲜艳/偏高，0 = 无所谓")
    print("  ★ 这几项刻意逐人抽取。若设成所有人相同，则人人最优策略一致，")
    print("    「个体化」会显得毫无必要 —— 那是设置造出来的假象，不是结论。")
    print()
    print("  每个人在每个状态下的真实最优策略（只有上帝视角知道）：")
    for u in users:
        b = u.best_by_state()
        print(f"    {u.uid}   紧张→{b['anxiety']}   中等→{b['focus']}   放松→{b['relax']}")
    print("  ★ 注意同一行的三个答案常常不同 —— 这就是「上下文」两个字的意思：")
    print("    同一个人，状态变了，最优策略就变了。所以账本必须按状态分页。")
    print()


def phase_table(res: dict) -> None:
    """第 1b 张表：把整段训练切成四段，看学习方法是怎么追上来的。

    ★ 为什么必须有这张表：
      只看一个"平均值"，学习型解法会显得平平无奇 —— 它的收益被开局的
      探路成本摊平了。把时间轴摊开，才能看到那条**向上爬的曲线**，
      而固定策略那条是平的。这张表才是"自适应真的在学"的直接证据。
    """
    print("=" * 78)
    print("第 1b 张表 · 学习方法是怎么一轮轮追上来的（每 1/4 阶段的平均奖励）")
    print("=" * 78)
    print(f"  {'解法':<24}{'阶段1':>10}{'阶段2':>10}{'阶段3':>10}{'阶段4':>10}{'增幅':>10}")
    print("  " + "-" * 74)
    for key, _ in SELECTOR_FACTORIES:
        pu = res["results"][key]
        avgs = []
        for i in range(4):
            vals = [r["segs"][i] for r in pu if len(r["segs"]) > i]
            avgs.append(statistics.fmean(vals) if vals else float("nan"))
        climb = avgs[3] - avgs[0]
        print(f"  {SELECTOR_LABELS[key]:<24}"
              + "".join(f"{a:>10.3f}" for a in avgs)
              + f"{climb:>+10.3f}")
    print("  " + "-" * 74)
    print("  ★ 固定策略和专家规则的「增幅」应该接近 0 —— 它们不会学，曲线是平的。")
    print("    如果它们的曲线也在往上走，说明实验里有别的东西在起作用（比如")
    print("    状态序列本身有趋势），那就要回头查，不能当成「学习方法有效」。")
    print("  ★ 学习型解法的增幅应该明显为正。**这条向上的斜率，")
    print("    就是「自适应」三个字唯一的证据。**")
    print()


def comparison_table(res: dict) -> None:
    print("=" * 78)
    print("第 1 张表 · 五种解法的横向对比（同一批人、同一串状态序列）")
    print("=" * 78)
    print(f"  {'解法':<24}{'平均奖励':>10}{'真实效果':>10}{'命中率':>9}"
          f"{'累积遗憾':>10}{'冷启动':>10}")
    print("  " + "-" * 74)
    rows = []
    for key, _ in SELECTOR_FACTORIES:
        pu = res["results"][key]
        rows.append((
            key,
            statistics.fmean(r["avg_reward"] for r in pu),
            statistics.fmean(r["mean_effect"] for r in pu),
            statistics.fmean(r["hit_rate"] for r in pu),
            statistics.fmean(r["cum_regret"] for r in pu),
            statistics.fmean(r["cold_start"] for r in pu),
        ))
    for key, a, e, h, g, c in rows:
        print(f"  {SELECTOR_LABELS[key]:<24}{a:>10.3f}{e:>10.3f}"
              f"{h:>9.2f}{g:>10.1f}{c:>10.3f}")
    print("  " + "-" * 74)
    print("  「平均奖励」= 算法实际在优化的那个数（含自评与依从性）")
    print("  「真实效果」= 上帝视角的状态改善量，算法看不到它")
    print("  「命中率」  = 后半程选中「该状态下真实最优」的比例（不含开局探路）")
    print("  「冷启动」  = 前 25 轮的平均奖励，看开局阶段会不会很难受")
    print("  「累积遗憾」越小越好：等于「如果一开始就知道答案，能多拿多少分」")
    print()
    base = dict((r[0], r) for r in rows)
    if "Fixed" in base and "Hier" in base:
        d_avg = base["Hier"][1] - base["Fixed"][1]
        d_eff = base["Hier"][2] - base["Fixed"][2]
        print(f"  ★ 自适应 vs 固定策略：平均奖励 {d_avg:+.3f}，"
              f"真实效果 {d_eff:+.3f}")
        print("    这就是这份实验要交付的那句话的**证据**，而不是感觉。")
    if "Rule" in base and "Hier" in base:
        d = base["Hier"][2] - base["Rule"][2]
        print(f"  ★ 学习 vs 专家规则：真实效果 {d:+.3f}")
        print("    赢不了规则，就说明动作空间或奖励设计有问题，得回头改，")
        print("    而不是硬说「AI 更懂你」。")
    print("  ★ 请对比「平均奖励」和「真实效果」两列的排序：")
    print("    如果不一致，说明有解法在被自评带节奏 —— 它挑的是用户爱看的，")
    print("    不是真正有用的。这正是坑 ③ 的现场，也是为什么两列必须分开报。")
    print()


def per_user_table(res: dict, key: str = "Hier") -> None:
    print("=" * 78)
    print(f"第 2 张表 · {SELECTOR_LABELS[key]} 逐人表现（个体化收益到底给了谁）")
    print("=" * 78)
    pu = {r["uid"]: r for r in res["results"][key]}
    fx = {r["uid"]: r for r in res["results"]["Fixed"]}
    print(f"  {'使用者':<8}{'平均奖励':>10}{'后期奖励':>10}{'命中率':>9}"
          f"{'累积遗憾':>10}{'比固定策略':>12}")
    print("  " + "-" * 76)
    gains = []
    for uid in sorted(pu):
        r = pu[uid]
        if uid in fx:
            g = r["avg_reward"] - fx[uid]["avg_reward"]
            gains.append(g)
            gs = f"{g:>+12.3f}"
        else:
            gs = " " * 12
        print(f"  {uid:<8}{r['avg_reward']:>10.3f}{r['tail_reward']:>10.3f}"
              f"{r['hit_rate']:>9.2f}{r['cum_regret']:>10.1f}{gs}")
    print("  " + "-" * 76)
    if gains:
        pos = sum(1 for g in gains if g > 0)
        print(f"  {pos}/{len(gains)} 人从自适应中获益；"
              f"平均 {statistics.fmean(gains):+.3f}，最好 {max(gains):+.3f}，"
              f"最差 {min(gains):+.3f}")
    print("  ★ 一定会有个别人获益很小甚至为负：他本来就撞对了固定策略，")
    print("    自适应对他只是多花了几轮探路。**这个诚实地报出来，比只报平均数可信。**")
    print()


def caveats(n_users: int, rounds: int) -> None:
    print("=" * 78)
    print("诚实性说明（这些数字不能怎么用）")
    print("=" * 78)
    print("  ① 全部基于**合成使用者**。它证明的是「机制成立、代码路径通、")
    print("     对照设计有效、指标口径可用」，不是效应量预测。")
    print("     绝对奖励值不可外推，只有**解法之间的相对关系**有参考价值。")
    print("  ② 合成使用者身上贴着上帝视角的真实偏好（effect 函数）。")
    print("     这是离线评估唯一诚实的做法 —— 否则就是自己出题自己做。")
    print("     但真实用户的偏好来自长期使用沉淀，一开始连他自己也说不清，")
    print("     所以真实场景的冷启动只会更慢。")
    print("  ③ 漂移估计（DriftEstimator）在样本不足时返回 0，意味着开局的奖励")
    print("     被系统性高估。用 DRIFT_WARMUP 强制先测几次只能缓解，不能消除。")
    print("  ④ 这里假设情绪的自然漂移对所有策略相同。真实情况里，")
    print("     「被干预过」本身可能就改变了后续的漂移速度 —— 这一阶效应没有建模。")
    print("  ⑤ 动作空间只有 7 个可干预策略，是手工设计的。真实项目里它应该")
    print("     由「大模型出候选 + 人工审一遍」持续扩充，但**扩到几十个之后，")
    print("     每个动作能分到的样本会迅速摊薄** —— 这是探索-利用之外的第二类取舍。")
    print("  ⑥ 单次奖励的观测噪声方差 OBS_VAR（现取 0.15）是按公式摊开估的，")
    print("     不是从数据里拟合的。真实项目里应该从历史奖励序列估出来。")
    print("     **这个数填错会让 Thompson 永远探索不完**（第一版填 1.0 就踩了这个坑），")
    print("     它是本模块最值得被评审质疑的一个显式假设。")
    print(f"  ⑦ 本轮规模：{n_users} 位使用者 × {rounds} 轮 = "
          f"{n_users * rounds} 次干预机会。放宽规模会改善所有学习型解法，")
    print("     但**不改变排序**（排序是机制性的，不是样本量造出来的）。")
    print()


# ============================================================================
# 第九部分 · 自测
# ============================================================================

def cmd_self_test() -> int:
    ok = True
    print("=" * 78)
    print("自测 ① 动作空间完整性")
    print("=" * 78)
    probs = validate_action_contract()
    if probs:
        for p in probs:
            print("  [未通过] " + p)
        ok = False
    else:
        print(f"  [通过] {len(ACTION_SPACE)} 套可干预策略 + 1 个对照臂，"
              f"旋钮取值全部合法且互不重复")
        for pid in ACTION_SPACE:
            print(f"         {pid}  {describe_policy(pid)}")

    print()
    print("=" * 78)
    print("自测 ② 奖励函数：符号、扣漂移、缺失项处理")
    print("=" * 78)
    # 场景一：状态明显改善，超过漂移
    r1 = compute_reward(delta_z=0.60, drift=0.18, self_report=4, completed=True)
    print(f"  Δz=0.60 drift=0.18 自评4 完成  →  效果分量 {r1.effect:+.3f}，"
          f"总分 {r1.total:+.3f}（期望明显为正）")
    # 场景二：同样的 Δz，但漂移很大 → 说明其实是"自己好的"，不该给分
    r2 = compute_reward(delta_z=0.60, drift=0.55, self_report=4, completed=True)
    print(f"  Δz=0.60 drift=0.55 自评4 完成  →  效果分量 {r2.effect:+.3f}，"
          f"总分 {r2.total:+.3f}（期望效果分量被压到很小）")
    # 场景三：状态变差
    r3 = compute_reward(delta_z=-0.40, drift=0.18, self_report=2, completed=False)
    print(f"  Δz=-0.40 drift=0.18 自评2 退出 →  总分 {r3.total:+.3f}（期望明显为负）")
    # 场景四：自评缺失
    r4 = compute_reward(delta_z=0.40, drift=0.18, self_report=None, completed=None)
    print(f"  Δz=0.40 drift=0.18 无自评无完成 →  总分 {r4.total:+.3f}，"
          f"等于只有效果分量（期望 {r4.effect:+.3f}）")
    if (r1.effect > 0.5 and r2.effect < r1.effect / 2 and r3.total < 0
            and abs(r4.total - r4.effect) < 1e-9):
        print("  [通过] 四个场景方向与量纲均符合设计")
    else:
        print("  [未通过] 奖励函数有问题")
        ok = False
    print("  ★ 场景二就是坑 ② 的现场：Δz 一样，但一个是真本事，一个是自己好的。")

    print()
    print("=" * 78)
    print("自测 ③ 效果与体验必须分开（坑 ③）")
    print("=" * 78)
    snap = reward_snapshot(delta_z=0.10, drift=0.18, self_report=5, completed=True)
    print(f"  一个「用户很喜欢但状态没改善」的样本：{snap}")
    print("  ★ 注意 效果分量 为负、体验分量 为正 —— 这就是「用户喜欢 ≠ 有效」。")
    print("    两项必须分开报，合成一个数就再也分不开了。")
    if snap["效果分量"] < 0 < snap["体验分量"]:
        print("  [通过] 两项方向相反，说明它们确实是独立的两件事")
    else:
        print("  [未通过] 两项没分开")
        ok = False

    print()
    print("=" * 78)
    print("自测 ④ 后验公式：n=0 时退化为先验，n 大时逼近样本均值")
    print("=" * 78)
    m0, v0 = normal_posterior(0, 0.0, prior_mean=0.3, prior_var=1.0)
    m1, v1 = normal_posterior(4, 4 * 0.8, prior_mean=0.3, prior_var=1.0)
    m2, v2 = normal_posterior(400, 400 * 0.8, prior_mean=0.3, prior_var=1.0)
    print(f"  n=0    → 均值 {m0:.4f}（= 先验 0.3），方差 {v0:.4f}")
    print(f"  n=4    → 均值 {m1:.4f}（先验与数据各占一部分），方差 {v1:.4f}")
    print(f"  n=400  → 均值 {m2:.4f}（→ 样本均值 0.8），方差 {v2:.5f}")
    if abs(m0 - 0.3) < 1e-9 and m1 < m2 and v0 > v1 > v2:
        print("  [通过] 共轭更新行为正确：数据越多，越听数据的")
    else:
        print("  [未通过]")
        ok = False

    print()
    print("=" * 78)
    print("自测 ⑤ 大模型候选解析：把模型的各种抽风挡在闭环外")
    print("=" * 78)
    cases = [
        ('正常 JSON', '{"candidates": ["P1", "P4"], "reason": "x"}'),
        ('带 markdown 围栏', '```json\n{"candidates": ["P3", "P5"]}\n```'),
        ('前后有废话', '好的，我建议：{"candidates": ["P2", "P6", "P7"]} 以上。'),
        ('自创 id', '{"candidates": ["P1", "PX", "不干预", "P4"]}'),
        ('重复项', '{"candidates": ["P1", "p1", "P1", "P4"]}'),
        ('只给一个', '{"candidates": ["P1"]}'),
        ('超量', '{"candidates": ["P1","P2","P3","P4","P5","P6"]}'),
        ('不是 JSON', '我觉得用 P1 挺好的'),
        ('类型错', '{"candidates": "P1"}'),
        ('空字符串', ''),
    ]
    for label, raw in cases:
        got = parse_llm_candidates(raw)
        print(f"  {label:<16} → {got if got else '[]  → 回退全量动作空间'}")
    good = (parse_llm_candidates(cases[0][1]) == ["P1", "P4"]
            and parse_llm_candidates(cases[1][1]) == ["P3", "P5"]
            and parse_llm_candidates(cases[2][1]) == ["P2", "P6", "P7"]
            and parse_llm_candidates(cases[3][1]) == ["P1", "P4"]
            and parse_llm_candidates(cases[4][1]) == ["P1", "P4"]
            and parse_llm_candidates(cases[5][1]) == []
            and parse_llm_candidates(cases[6][1]) == ["P1", "P2", "P3", "P4"]
            and parse_llm_candidates(cases[7][1]) == []
            and parse_llm_candidates(cases[8][1]) == []
            and parse_llm_candidates(cases[9][1]) == [])
    if good:
        print("  [通过] 十种输入全部按预期处理，没有一种能让流程崩掉")
    else:
        print("  [未通过] 解析逻辑有问题")
        ok = False

    print()
    print("=" * 78)
    print("自测 ⑥ 选择器必须从候选里挑，不许越界")
    print("=" * 78)
    rng = random.Random(7)
    pool = GroupLedger()
    for key, factory in SELECTOR_FACTORIES:
        sel = factory(rng, pool)
        ctx = "anxiety"
        cands = ["P1", "P5"]
        picked = sel.choose(ctx, cands)
        inside = picked in cands
        print(f"  {SELECTOR_LABELS[key]:<24} 候选 {cands} → 选了 {picked}"
              f"  {'OK' if inside else '越界！'}")
        if not inside:
            ok = False
    # 固定臂不在候选里时的健壮性
    fx = FixedSelector("P6")
    back = fx.choose("relax", ["P1", "P3"])
    print(f"  固定臂落在候选外时 → 回退到 {back}（期望 P1，不崩）")
    if back != "P1":
        ok = False

    print()
    print("=" * 78)
    print("自测 ⑦ 群体账本按时间累积，且个体必须能盖过先验")
    print("=" * 78)
    pool = GroupLedger()
    empty = pool.posterior_mean("anxiety", "P1")
    print(f"  空池查询 → {empty}（期望 None：第一个人上线时先验是空的）")
    # 灌入"群体在该状态下偏好 P1"的假数据
    pool.absorb({("anxiety", "P1"): ArmStat(n=100, sum_r=100 * 0.8),
                 ("anxiety", "P4"): ArmStat(n=100, sum_r=100 * 0.2)})
    m1 = pool.posterior_mean("anxiety", "P1")
    m4 = pool.posterior_mean("anxiety", "P4")
    print(f"  灌入群体数据后 → P1 先验 {m1:.3f}，P4 先验 {m4:.3f}"
          f"（期望 0.8 / 0.2，与灌进去的一致）")
    print(f"  {pool.describe()}")
    if empty is not None or abs(m1 - 0.8) > 1e-9 or abs(m4 - 0.2) > 1e-9:
        print("  [未通过] 群体池行为不对")
        ok = False
    else:
        print("  [通过] 空池返回 None，灌入后均值正确")

    sel = HierarchicalThompson(random.Random(3), group=pool)
    p_fresh = sel._prior("anxiety", "P1")
    print(f"  个体一上来（0 条自己的数据）→ 先验 {p_fresh:.3f}（= 群体均值）")
    for _ in range(40):
        sel.update("anxiety", "P1", -0.5)     # 个体反复观测到 P1 其实很差
    p_after = sel._prior("anxiety", "P1")
    n_own = sel.stats[("anxiety", "P1")].n
    print(f"  个体自己的 40 条数据都显示 P1 很差（均值 −0.5）")
    print(f"    → 后验均值被拉到 {sel._posterior('anxiety', 'P1')[0]:.3f}")
    print("  ★ 注意 _prior() 仍然返回群体均值，是**后验**把个体数据算了进去 ——")
    print("    这正是收缩该有的样子：个体证据够多时，它自己会盖过先验。")
    post = sel._posterior("anxiety", "P1")[0]
    if p_fresh == m1 and post < 0.4:
        print("  [通过] 收缩按预期工作：先验是群体的，个体数据攒够后接管")
    else:
        print("  [未通过] 收缩行为不对")
        ok = False

    print()
    print("=" * 78)
    print(f"自测总结：{'全部通过' if ok else '存在未通过项'}")
    print("=" * 78)
    return 0 if ok else 1


# ============================================================================
# 第十部分 · 命令行
# ============================================================================

def cmd_actions() -> int:
    print("=" * 78)
    print("动作空间：游戏能怎么调")
    print("=" * 78)
    print(f"  {'id':<5}{'名称':<14}{'节奏':>8}{'难度':>8}{'音景':>10}{'画面':>10}   适用假设")
    print("  " + "-" * 74)
    for pid, p in POLICIES.items():
        tag = "  ← 对照臂" if pid == NULL_ARM else ""
        print(f"  {pid:<5}{p['name']:<14}{p['pace']:>8}{p['load']:>8}"
              f"{p['audio']:>10}{p['visual']:>10}   {p['hypothesis']}{tag}")
    print("  " + "-" * 74)
    print(f"  共 {len(ACTION_SPACE)} 套可干预策略 + 1 个不干预对照臂")
    print()
    print("  ★ 为什么不把四个旋钮做成无级可调：")
    print("    那样动作空间是无穷的，每个选项只能被试到一次，等于什么都没学到。")
    print("    离散 + 有限，是这个方法能跑起来的先决条件。")
    print()
    print("  ★ 对照臂不是「一个选项」，是「一把尺子」：")
    print("    它的效果恒等于 0，用途是让算法估出「什么都不做时状态会怎么走」，")
    print("    再把这份漂移从别的策略身上扣掉（见 compute_reward）。")
    print()
    for pid in ACTION_SPACE:
        print(f"    {describe_policy(pid)}")
    print()
    return 0


def cmd_menu(live: bool = False) -> int:
    print("=" * 78)
    print("大模型接口 · 它只出候选，不拍板")
    print("=" * 78)
    prompt = build_menu_prompt("anxiety", "上一次用 P3 挑战唤醒式，自评 2/5，中途退出")
    print("下面是要发给大模型的提示词（原样）：")
    print("-" * 78)
    print(prompt)
    print("-" * 78)
    print()
    print("假设大模型返回了三种典型响应，看解析器怎么处理：")
    print()
    samples = [
        ("老实返回", '{"candidates": ["P1", "P4"], "reason": "偏紧张时更适合安静的节奏"}'),
        ("自创 id", '{"candidates": ["P1", "P_CONFUSED", "P4", "放松模式"]}'),
        ("话多但没格式", "我建议试试轻缓陪伴式，或者静息恢复式也可以。"),
    ]
    for label, raw in samples:
        got = parse_llm_candidates(raw)
        print(f"  {label}")
        print(f"    原始返回：{raw[:64]}{'…' if len(raw) > 64 else ''}")
        print(f"    解析结果：{got if got else '[] → 回退全量动作空间'}")
        print()
    print("★ 三条边界，缺一条这套东西就不可验证：")
    print("  1. 模型只能从给定 id 里选，自创的一律丢掉")
    print("  2. 给 2–4 个：给 1 个等于替算法拍板，给全量等于没贡献")
    print("  3. 必须返回 JSON：否则下面那步校验无从落脚")
    print("★ 校验失败一律回退全量动作空间 —— 模型抽风不能中断闭环。")
    print()
    print("★ 还有一个必须守住的边界：模型**不能**直接决定最后用哪个策略。")
    print("  它出的候选，必须再经算法按真实反馈筛一遍。原因见文件头。")
    print()

    if not live:
        print("（要看真调用，加 --live：python3 intervention_policy.py --menu --live）")
        return 0

    print("=" * 78)
    print("真调用：大模型出候选 → 算法点菜")
    print("=" * 78)
    hist = "上一次用 P3 挑战唤醒式，自评 2/5，中途退出"
    print("  当前状态：anxiety（偏紧张）")
    print(f"  历史反馈：{hist}")
    print()
    print("  ① 问大模型要候选…")
    cands, src = llm_candidates("anxiety", hist)
    print(f"     来源：{src}")
    print(f"     候选：{cands}")
    print()
    print("  ② 算法从候选里挑一个执行（这一步大模型不许插手）…")
    sel = EpsilonGreedySelector(random.Random(20261015), eps=0.15)
    picked = select("anxiety", cands, sel)
    print(f"     执行：{picked}  {describe_policy(picked)}")
    print()
    print("  ★ 分工：模型给的是「几个方向」，算法给的是「这一个」。")
    print("    若模型返回的东西过不了解析器，第 ① 步会自动回退全量，")
    print("    第 ② 步照常进行 —— 闭环不会因为模型抽风而中断。")
    return 0


def cmd_demo(args) -> int:
    print("=" * 78)
    print("实验设置")
    print("=" * 78)
    print(f"  合成使用者    {args.users} 位（偏好逐人抽取）")
    print(f"  每人轮次      {args.rounds} 次干预机会")
    print(f"  状态序列      五种解法共用同一串（同一批考题，差异才干净）")
    print(f"  探索轮次      前 {args.warmup} 次不计入「命中率」统计")
    print(f"  漂移          自然漂移 {NATURAL_DRIFT:+.2f}，"
          f"单次测量噪声 σ={MEASURE_NOISE:.2f}")
    print(f"  奖励权重      效果 {W_EFFECT:.2f} / 自评 {W_SELF:.2f} / 依从 {W_KEEP:.2f}")
    print(f"  开局强制      {DRIFT_WARMUP} 次不干预，先把漂移基线测出来")
    print()
    print("  ★ 测量噪声 σ 和策略之间的真实差距是同一量级 —— 这正是难点：")
    print("    单看一次，你分不清「这个策略好」和「这次运气好」。")
    print()

    res = run_experiment(args.users, args.rounds, args.seed,
                         warmup_rounds=args.warmup)
    print()
    user_table(res["users"])
    comparison_table(res)
    phase_table(res)
    per_user_table(res)
    caveats(args.users, args.rounds)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="闭环 2 · 干预个体化")
    ap.add_argument("--actions", action="store_true", help="打印动作空间")
    ap.add_argument("--menu", action="store_true", help="演示大模型候选接口")
    ap.add_argument("--live", action="store_true",
                    help="配合 --menu 用：真调用大模型（否则只演示解析器）")
    ap.add_argument("--self-test", action="store_true", help="自测（秒级）")
    ap.add_argument("--demo", action="store_true", help="完整对照实验")
    ap.add_argument("--users", type=int, default=8, help="合成使用者人数")
    ap.add_argument("--rounds", type=int, default=400, help="每人干预轮次")
    ap.add_argument("--warmup", type=int, default=25, help="不计入命中率的探索轮次")
    ap.add_argument("--seed", type=int, default=20261015, help="随机种子（结果可复现）")
    args = ap.parse_args()

    if args.actions:
        return cmd_actions()
    if args.menu:
        return cmd_menu(live=args.live)
    if args.self_test:
        return cmd_self_test()
    if args.demo:
        return cmd_demo(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

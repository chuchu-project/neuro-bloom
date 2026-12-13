"""情绪状态词表：维度数值 → 情绪状态词 → 屏幕上那句话

三层职责，别串味：

    数值层    效价 0.31 ／ 唤醒 0.72 ／ 置信度 0.68
              → 给算法、数据库、答辩材料。**不出现在用户界面**
    词层      紧张 ／ 平静 ／ 低落 ／ 有活力
              → 封闭词表，每个词有量表出处。**这一层是核心**
    句式层    「刚才那会儿，你看起来有点紧张」
              → 屏幕上真正出现的那句话。口吻由规则定

═══════════════════════════════════════════════════════════════════════
本文件修正的一个重要认识偏差
═══════════════════════════════════════════════════════════════════════

早先的版本把这件事理解成「专业 vs 人话」，于是给出了「舒展／有劲儿／
提不起劲／绷着」这类生活化措辞。这个二分是错的，错在两处：

  ① **情绪状态词本身就是可懂词。**「紧张」「平静」「低落」——心理量表在用，
     普通人天天在用，二者是同一个词。这里不需要「翻译」，只存在一个交集。
     换成「舒展／有劲儿」反而把专业性丢了：心理产品满口儿语，既不专业、
     也不严肃，还丢掉了量表出处这个可引用的凭据。

  ② **真正该守住的分界是「维度参数 vs 情绪状态词」。**
     ✗「你处于高效价高唤醒」 —— 把模型内部坐标甩给用户，用户既看不懂、
        也不该看到；这等于把仪表盘拆给乘客看。
     ✓「这会儿有点紧张」     —— 情绪谱系里的正常状态，用户认、量表也认。

  ③ **合规红线不在词，在句式。**「焦虑」这个词能不能用，取决于**谁在说、
     什么口吻**：
       用户自评里选的「焦虑」  → 完全安全，那是用户在描述自己
       系统说的「你焦虑了」    → 有诊断感，要改口吻
       系统说的「有点焦虑」/「看着有点紧张」 → 观察式描述，可以
     所以本文件禁用的是**诊断标签**（焦虑症、抑郁、情绪障碍、异常），
     不是**情绪状态词**（焦虑、紧张、烦躁、低落）。这两者性质不同，
     混为一谈会把自己的手捆死。

═══════════════════════════════════════════════════════════════════════
为什么词表必须封闭
═══════════════════════════════════════════════════════════════════════

词表 = 枚举常量，不是让大模型自由遣词造句。三个理由：
  ① 说法稳定 —— 同一个状态，不同时间说法一致，用户才能纵向比较
  ② 可审计   —— 每个词都有量表出处，评委追问「你凭什么这么说」答得出
  ③ 可控     —— 自由生成迟早冒出诊断标签，而措辞事故在医疗赛道代价很高

大模型的位置：**方向由这张表定死，措辞由模型润色。**
同样是「紧张」，对第一次出现的用户说「我们慢慢来」，对连续三天紧张的用户
说「还是有点紧张？把呼气再放长一点试试」——方向不变，只是更贴合情境。

用法：
    python3 state_lexicon.py --self-test        自检（词表完整性、句式、红线扫描）
    python3 state_lexicon.py --demo             四个象限 + 低置信度，逐个打印
    python3 state_lexicon.py --check "你焦虑了"  扫一段文案，看触了什么线
"""

from __future__ import annotations

import argparse
import sys

# ============================================================================
# 第一部分 · 封闭词表（每条都带量表出处）
# ============================================================================
#
# 三个来源，各有分工：
#   PANAS   —— Positive and Negative Affect Schedule，正负情绪量表，20 个条目
#              中文版条目形如「紧张的」「心神不宁的」「烦躁的」「沮丧的」
#   UMACL   —— UWIST Mood Adjective Checklist，本身就是**二维**形容词清单：
#              能量唤醒（energetic–tired）× 紧张唤醒（calm–tense）
#              这个二维结构与我们「效价 × 唤醒」几乎同构，所以是主词库
#   STAI    —— State-Trait Anxiety Inventory 的**状态**分量表
#              专门测「此刻的焦虑水平」，是正常心理现象，不是诊断工具
#
# 每个词条：word 中文词 / en 对应英文原词 / source 量表出处 / tier 用词层次

LEXICON: dict[str, dict] = {
    # ── 低效价 · 高唤醒：紧张唤醒高（UMACL tense 端）──────────────────
    "紧张": {
        "en": "tense / nervous",
        "source": "UMACL 紧张唤醒维度高端（calm–tense）；PANAS 负面情绪条目",
        "tier": "主词",
    },
    "焦虑": {
        "en": "anxious",
        "source": "STAI 状态焦虑分量表（测「此刻的焦虑水平」，非诊断）；PANAS-X 恐惧分量表",
        "tier": "主词",
    },
    "烦躁": {
        "en": "irritable",
        "source": "PANAS 负面情绪条目",
        "tier": "备选",
    },
    "心神不宁": {
        "en": "jittery",
        "source": "PANAS 负面情绪条目",
        "tier": "备选",
    },
    "紧绷": {
        "en": "tense（口语变体）",
        "source": "对应 UMACL tense 端，本方案自定的口语变体",
        "tier": "口语变体",
    },

    # ── 低效价 · 低唤醒：能量唤醒低（UMACL tired 端）──────────────────
    "低落": {
        "en": "downhearted / blue",
        "source": "PANAS 负面情绪条目",
        "tier": "主词",
    },
    "疲倦": {
        "en": "tired",
        "source": "UMACL 能量唤醒维度低端（energetic–tired）",
        "tier": "主词",
    },
    "提不起劲": {
        "en": "listless（口语变体）",
        "source": "对应 UMACL 低能量唤醒，本方案自定的口语变体",
        "tier": "口语变体",
    },

    # ── 高效价 · 低唤醒：紧张唤醒低（UMACL calm 端）───────────────────
    "平静": {
        "en": "calm",
        "source": "UMACL 紧张唤醒维度低端（calm–tense）",
        "tier": "主词",
    },
    "放松": {
        "en": "relaxed",
        "source": "UMACL calm 端近义；PANAS 正向情绪常见条目",
        "tier": "主词",
    },
    "踏实": {
        "en": "settled",
        "source": "UMACL calm 端近义，本方案选用的中文对应",
        "tier": "备选",
    },

    # ── 高效价 · 高唤醒：能量唤醒高（UMACL energetic 端）──────────────
    "有活力": {
        "en": "energetic / active",
        "source": "UMACL 能量唤醒维度高端；PANAS 正向情绪条目（active）",
        "tier": "主词",
    },
    "清爽": {
        "en": "fresh",
        "source": "UMACL energetic 端近义，本方案选用的中文对应",
        "tier": "主词",
    },
    "兴致高": {
        "en": "interested / enthusiastic",
        "source": "PANAS 正向情绪条目（interested, enthusiastic）",
        "tier": "备选",
    },
}

# ============================================================================
# 第二部分 · 四象限映射：内部判定 → 词
# ============================================================================
#
# 象限命名用 (valence, arousal)：valence ∈ {pos, neg}，arousal ∈ {high, low}
# 这个词**只在这张表里出现**，不进入句式层、更不进入用户界面。

QUADRANTS: dict[tuple[str, str], dict] = {
    ("pos", "low"): {
        "primary": "平静",
        "alts": ["放松", "踏实"],
        "meaning": "正向、低唤醒",
        "guide": "不打搅。保持就是最好的结果——此刻不需要干预",
    },
    ("pos", "high"): {
        "primary": "有活力",
        "alts": ["清爽", "兴致高"],
        "meaning": "正向、高唤醒",
        "guide": "可顺势做需要投入的事；若已接近休息时段，也可引导转入平静",
    },
    ("neg", "low"): {
        "primary": "低落",
        "alts": ["疲倦", "提不起劲"],
        "meaning": "负向、低唤醒",
        "guide": "温和唤醒：轻节奏、短时长的引导，先把启动门槛降下来",
    },
    ("neg", "high"): {
        "primary": "紧张",
        "alts": ["焦虑", "烦躁", "心神不宁", "紧绷"],
        "meaning": "负向、高唤醒",
        "guide": "放松引导：偏向长呼气的呼吸练习，节奏放慢",
    },
}

# ============================================================================
# 第三部分 · 句式层：决定「谁在说、什么口吻」
# ============================================================================
#
# 同一个词，进不同的句式，合规等级完全不同。这是本文件最容易被忽略的一节。
#
#   观察式（可对外）「刚才那会儿，你看起来有点紧张。」
#   判定式（不可对外）「检测到你处于高唤醒负效价状态。」「你焦虑。」
#
# 差别在两点：① 有没有软化词（看起来／那会儿／有点）；② 主语是观察还是断言。

SENTENCE_RULES = {
    "observe": "用观察口吻，不用判定口吻：主语是「我的观察」，不是「你就是」",
    "soften": "保留软化词（看起来／那会儿／有点），不要写成断言",
    "no_promise": "不承诺因果与疗效：「试试看」可以，「照做就会好」不行",
    "no_judge": "不做价值判断：不安等于不好，不说不该这样",
}

SENTENCE_TEMPLATES = {
    "first_time": "刚才那会儿，你看起来有点{word}。",
    "recurring": "还是有点{word}？我们慢慢来。",
    "trend": "这几天有几次都有点{word}。要不要把呼气放长一点试试？",
    "positive_calm": "这会儿挺{word}的。就这样待一会儿就挺好。",
    "positive_energized": "看着挺{word}的，趁这个状态做点想做的事吧。",
    "low_confidence": "我还在慢慢熟悉你的节奏。",
}

# ============================================================================
# 第四部分 · 合规红线：禁的是诊断标签，不是情绪状态词
# ============================================================================

# ① 诊断标签 —— 绝对不出现（这些是医学结论，不是我们能下的）
FORBIDDEN_DIAGNOSIS = [
    "焦虑症", "抑郁症", "抑郁状态", "情绪障碍", "精神障碍", "心理障碍",
    "异常", "病态", "确诊", "患有", "疑似", "症", "患者", "病情",
]

# ② 内部坐标外泄 —— 维度参数不得出现在用户界面
FORBIDDEN_INTERNAL = [
    "效价", "唤醒", "valence", "arousal", "FAA", "z 值", "z值",
    "置信度", "阈值", "分类器", "特征向量", "频带", "功率谱",
]

# ③ 因果承诺 —— 不承诺疗效
FORBIDDEN_PROMISE = [
    "保证", "一定会", "就能", "治愈", "疗效", "治好", "改善症状", "治疗",
]

# ④ 处方口吻 —— 不给建议、不下指令
FORBIDDEN_PRESCRIBE = [
    "建议你", "你必须", "应该每天", "每日必做", "医嘱", "按疗程",
]

RED_LINES = [
    ("诊断标签", FORBIDDEN_DIAGNOSIS,
     "焦虑症／抑郁／障碍是医学结论，不是我们能下的。注意：「焦虑」「紧张」作为"
     "**情绪状态词**可以用，加上「症」字性质就变了"),
    ("内部坐标外泄", FORBIDDEN_INTERNAL,
     "用户看到的应该是状态名，不是模型坐标。把「效价 0.31」给他看，等于把仪表盘拆给乘客"),
    ("因果承诺", FORBIDDEN_PROMISE,
     "可以请用户「试试看」，不能承诺「就会好」。疗效宣称在医疗赛道是硬红线"),
    ("处方口吻", FORBIDDEN_PRESCRIBE,
     "我们是陪伴与引导工具，不是给建议的角色。把选择权留在用户手里"),
]


# ============================================================================
# 第五部分 · 对外接口
# ============================================================================

def describe(valence: str, arousal: str, confidence: float = 1.0,
             seen_before: int = 0) -> dict:
    """把内部判定转成可以给用户看的一句话。

    参数
        valence     "pos" 或 "neg"
        arousal     "high" 或 "low"
        confidence  判定置信度，低于 CONFIDENCE_MIN 时不出状态词
        seen_before 这个状态此前出现过几次（用于选句式，0 = 第一次）

    返回
        {
          "word":     选定的情绪状态词（低置信度时为 None）
          "quadrant": 象限名（仅供内部日志，不可进界面）
          "sentence": 屏幕上真正出现的那句话
          "guide":    引导方向（给策略层用）
          "level":    "ok" / "low_confidence"
        }
    """
    from_config_min = _confidence_min()

    if confidence < from_config_min:
        # 置信度不足：不出状态词，说"我还在了解你"，并且不发起干预
        return {
            "word": None,
            "quadrant": None,
            "sentence": SENTENCE_TEMPLATES["low_confidence"],
            "guide": "不发起干预。置信度不够时，宁可不说也不猜",
            "level": "low_confidence",
        }

    q = QUADRANTS.get((valence, arousal))
    if q is None:
        raise ValueError(f"未知象限：valence={valence!r}, arousal={arousal!r}")

    word = q["primary"]

    # 选句式：正向低唤醒（平静）单独一套措辞——对好状态不要说"有点"
    if (valence, arousal) == ("pos", "low"):
        sentence = SENTENCE_TEMPLATES["positive_calm"].format(word=word)
    elif (valence, arousal) == ("pos", "high"):
        sentence = SENTENCE_TEMPLATES["positive_energized"].format(word=word)
    elif seen_before >= 2:
        sentence = SENTENCE_TEMPLATES["trend"].format(word=word)
    elif seen_before == 1:
        sentence = SENTENCE_TEMPLATES["recurring"].format(word=word)
    else:
        sentence = SENTENCE_TEMPLATES["first_time"].format(word=word)

    return {
        "word": word,
        "quadrant": f"{valence}_{arousal}",
        "sentence": sentence,
        "guide": q["guide"],
        "level": "ok",
    }


def _confidence_min() -> float:
    """读项目的置信度门槛；读不到就用 0.55（与 config.py 保持一致）。"""
    try:
        import config  # type: ignore
        return float(getattr(config, "CONFIDENCE_MIN", 0.55))
    except Exception:
        return 0.55


def scan_text(text: str) -> list[tuple[str, str, str]]:
    """扫一段文案，返回触犯的红线。

    返回 [(类别, 命中的词, 说明), ...]；空列表表示这段文案可以对外。
    """
    hits: list[tuple[str, str, str]] = []
    for name, words, why in RED_LINES:
        for w in words:
            if w in text:
                hits.append((name, w, why))
    return hits


def lexicon_sources() -> list[tuple[str, str, str]]:
    """词表 + 出处，导出成清单（写方案附录用）。"""
    rows = []
    for word, meta in LEXICON.items():
        rows.append((word, meta["en"], meta["source"]))
    return rows


# ============================================================================
# 第六部分 · 自检与演示
# ============================================================================

def cmd_self_test() -> int:
    print("词表自检\n")
    ok = True

    # ① 每个象限的主词都必须在词表里，备选词也必须在
    print("① 象限映射完整性")
    for quad, meta in QUADRANTS.items():
        words = [meta["primary"]] + meta["alts"]
        missing = [w for w in words if w not in LEXICON]
        flag = "✓" if not missing else f"✗ 词表缺：{missing}"
        print(f"   {quad[0]:3s}/{quad[1]:4s}  主词={meta['primary']:4s} 备选={len(meta['alts'])} 个  {flag}")
        ok = ok and not missing

    # ② 每个词都必须有出处
    print("\n② 词表出处完整性")
    no_src = [w for w, m in LEXICON.items() if not m.get("source")]
    print(f"   共 {len(LEXICON)} 个词，缺出处的 {len(no_src)} 个  {'✓' if not no_src else '✗'}")
    ok = ok and not no_src

    # ③ 描述接口：四个象限都能出句子，且都不触线
    print("\n③ 四个象限出句 + 红线扫描")
    for valence in ("pos", "neg"):
        for arousal in ("low", "high"):
            d = describe(valence, arousal, confidence=0.9, seen_before=0)
            hits = scan_text(d["sentence"])
            flag = "✓" if not hits else f"✗ 触线 {[h[1] for h in hits]}"
            print(f"   {valence}/{arousal:4s} → 「{d['sentence']}」 {flag}")
            ok = ok and not hits

    # ④ 低置信度：不得出状态词
    print("\n④ 低置信度行为")
    d = describe("neg", "high", confidence=0.40)
    good = d["word"] is None and d["level"] == "low_confidence"
    print(f"   置信度 0.40 → word={d['word']} level={d['level']}  {'✓' if good else '✗'}")
    print(f"   句子：「{d['sentence']}」")
    ok = ok and good

    # ⑤ 红线扫描：该抓的抓到，该放的放过
    print("\n⑤ 红线扫描的判别力")
    cases = [
        ("你焦虑了，这是典型的焦虑症表现", True, "含诊断标签，应判为触线"),
        ("刚才那会儿，你看起来有点紧张", False, "情绪状态词的观察式表述，应放过"),
        ("检测到你处于低效价高唤醒状态", True, "内部坐标外泄，应判为触线"),
        ("试着这样呼吸看看感觉如何", False, "不承诺，应放过"),
        ("跟着做你就能治好焦虑", True, "疗效承诺，应判为触线"),
        ("你这周有 3 天报告了焦虑，可以试试提前训练", False, "复述用户自评 + 建议，应放过"),
    ]
    for text, should_hit, why in cases:
        hits = scan_text(text)
        got = bool(hits)
        flag = "✓" if got == should_hit else "✗"
        hitdesc = f"命中 {[h[1] for h in hits]}" if hits else "无命中"
        print(f"   {flag} 「{text}」  → {hitdesc}")
        print(f"      （预期：{'触线' if should_hit else '放过'}；{why}）")
        ok = ok and (got == should_hit)

    print("\n" + ("自检全部通过" if ok else "自检未通过，看上面的 ✗"))
    return 0 if ok else 1


def cmd_demo() -> int:
    from_config_min = _confidence_min()
    print("四象限与低置信度：内部判定 → 情绪状态词 → 屏幕上那句话\n")
    print(f"（置信度门槛取自 config.CONFIDENCE_MIN = {from_config_min}）\n")

    for valence in ("pos", "neg"):
        for arousal in ("low", "high"):
            d = describe(valence, arousal, confidence=0.88, seen_before=0)
            print(f"  ── 内部判定：{valence} / arousal={arousal}")
            print(f"     状态词  ：{d['word']}（备选：{'、'.join(QUADRANTS[(valence, arousal)]['alts'])}）")
            print(f"     屏幕上  ：「{d['sentence']}」")
            print(f"     引导方向：{d['guide']}")
            print()

    print("  ── 同一状态、第二次出现时换个说法（避免每次一模一样）")
    print(f"     「{describe('neg', 'high', 0.88, seen_before=1)['sentence']}」")
    print(f"     「{describe('neg', 'high', 0.88, seen_before=3)['sentence']}」")
    print()
    print("  ── 置信度不足")
    d = describe("neg", "high", confidence=0.42)
    print(f"     「{d['sentence']}」")
    print(f"     引导方向：{d['guide']}")
    print()
    print("  注意这四行词：紧张／平静／低落／有活力 —— 每一个都是既在心理量表里、")
    print("  也在日常用语里的词。所以「专业」和「用户看得懂」在这里不是权衡，是交集。")
    return 0


def cmd_check(text: str) -> int:
    hits = scan_text(text)
    print(f"扫描：「{text}」\n")
    if not hits:
        print("  未触线。这段文案可以对外。")
        return 0
    for name, word, why in hits:
        print(f"  ✗ [{name}] 命中「{word}」")
        print(f"     {why}\n")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(
        description="情绪状态词表：内部判定 → 情绪状态词 → 对外那句话",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 --self-test 确认词表与红线扫描都正常，再跑 --demo 看四象限的措辞。",
    )
    ap.add_argument("--self-test", action="store_true", help="自检词表与红线扫描")
    ap.add_argument("--demo", action="store_true", help="打印四个象限与低置信度的措辞")
    ap.add_argument("--check", metavar="TEXT", help="扫描一段文案，看是否触线")
    ap.add_argument("--sources", action="store_true", help="导出词表与量表出处")
    args = ap.parse_args()

    if args.self_test:
        return cmd_self_test()
    if args.demo:
        return cmd_demo()
    if args.check:
        return cmd_check(args.check)
    if args.sources:
        print(f"{'词':8s} {'对应英文':26s} 量表出处")
        print("-" * 96)
        for word, en, src in lexicon_sources():
            print(f"{word:8s} {en:26s} {src}")
        return 0
    ap.print_help()
    print()
    print("提示：先跑 python3 state_lexicon.py --self-test")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""骰子判定与赔率数学层。

设计原则
--------
1. 纯函数、零依赖、无副作用。可被任意宿主环境导入而不触发网络/文件/线程。
2. 所有概率与返还率在此处算成常量，页面与通知直接引用，避免各处重复硬编码。
3. 本模块只做"判定"与"数学"，不做任何决策、不产生任何写操作。

站点规则（据需求文档第二节）
--------------------------
- 三颗骰子，点数 1-6。
- 顺子：三颗点数排序后相邻差均为 1，即 {1,2,3} / {2,3,4} / {3,4,5} / {4,5,6}。
- 豹子：三颗点数完全相同，共 6 种。
- 明确排除：1,1,2 与 6,6,1 不算顺子（存在重复点数即不是顺子）。
- 大/小：仅用于统计展示，不作为本插件的参与玩法（标题里的「大/小」只做展示）。
- 这是 HDSky 站点内的魔力娱乐，参与的是魔力点数，不涉及资金、不可兑换现金；
  但返还率数学与资金无关，仍然成立：顺子 86.67%、豹子 91.67%，均为负期望。
"""

from __future__ import annotations

from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# 玩法标识
# ---------------------------------------------------------------------------

SHUNZI = "shunzi"
BAOZI = "baozi"
OTHER = "other"

#: 站点赔率（中一注返还的倍数，含本金口径按站点实际结算为准）
PAYOUT: dict[str, float] = {
    SHUNZI: 7.8,
    BAOZI: 33.0,
}

#: 单局可能结果总数
TOTAL_OUTCOMES = 6 ** 3  # 216

#: 各玩法命中组合数
HIT_COUNT: dict[str, int] = {
    SHUNZI: 24,  # 4 种顺子 × 3! 排列
    BAOZI: 6,    # 6 种豹子
}

#: 真实概率
PROB: dict[str, float] = {
    SHUNZI: HIT_COUNT[SHUNZI] / TOTAL_OUTCOMES,  # 0.111111...
    BAOZI: HIT_COUNT[BAOZI] / TOTAL_OUTCOMES,    # 0.027777...
}

#: 公平赔率（零抽水时应给出的倍数 = 1 / 概率）
FAIR_PAYOUT: dict[str, float] = {
    SHUNZI: TOTAL_OUTCOMES / HIT_COUNT[SHUNZI],  # 9.0
    BAOZI: TOTAL_OUTCOMES / HIT_COUNT[BAOZI],    # 36.0
}

#: 返还率（期望回收比例）。小于 1 即为负期望。
RETURN_RATE: dict[str, float] = {
    SHUNZI: PROB[SHUNZI] * PAYOUT[SHUNZI],  # 0.86666...
    BAOZI: PROB[BAOZI] * PAYOUT[BAOZI],     # 0.91666...
}

#: 每投入 1 点魔力的期望净损失
HOUSE_EDGE: dict[str, float] = {
    k: 1.0 - v for k, v in RETURN_RATE.items()
}


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------

def _normalize(roll: Sequence[int]) -> tuple[int, int, int]:
    """校验并规范化一次开奖结果。

    Raises:
        ValueError: 点数不是三个 1-6 的整数。
    """
    if len(roll) != 3:
        raise ValueError(f"开奖结果必须为 3 个点数，收到 {len(roll)} 个: {roll!r}")
    values = []
    for x in roll:
        if isinstance(x, bool) or not isinstance(x, int):
            raise ValueError(f"点数必须为整数，收到 {type(x).__name__}: {x!r}")
        if not 1 <= x <= 6:
            raise ValueError(f"点数必须在 1-6 之间，收到 {x!r}")
        values.append(x)
    return values[0], values[1], values[2]


def classify(roll: Sequence[int]) -> str:
    """判定一次开奖属于哪种玩法。

    Args:
        roll: 三个点数，顺序无关。

    Returns:
        ``"shunzi"`` / ``"baozi"`` / ``"other"``。

    Examples:
        >>> classify([4, 5, 6])
        'shunzi'
        >>> classify([6, 6, 6])
        'baozi'
        >>> classify([1, 1, 2])
        'other'
    """
    a, b, c = _normalize(roll)

    if a == b == c:
        return BAOZI

    ordered = sorted((a, b, c))
    # 严格递增且相邻差为 1 —— 存在任何重复点数时差为 0，自然被排除
    if ordered[1] - ordered[0] == 1 and ordered[2] - ordered[1] == 1:
        return SHUNZI

    return OTHER


def is_shunzi(roll: Sequence[int]) -> bool:
    return classify(roll) == SHUNZI


def is_baozi(roll: Sequence[int]) -> bool:
    return classify(roll) == BAOZI


def size_of(roll: Sequence[int]) -> str:
    """返回大小分类，**仅供统计展示**。

    站点常见口径为 11-18 为大、3-10 为小（三同点通常另有规则）。
    本插件不下注大小，此函数不得被任何下注分支调用。
    """
    total = sum(_normalize(roll))
    return "big" if total >= 11 else "small"


def total_of(roll: Sequence[int]) -> int:
    return sum(_normalize(roll))


def label_of(roll: Sequence[int]) -> str:
    """返回用于展示的结果标签：顺子 / 豹子 / 大 / 小。

    与站点标题里的 ``【 大/小/顺子/豹子 】`` 一致：先判豹子、顺子，
    其余按点数和归为 大（>=11）/ 小（<=10）。绝不返回「其他」。
    """
    c = classify(roll)
    if c == BAOZI:
        return "豹子"
    if c == SHUNZI:
        return "顺子"
    return "大" if size_of(roll) == "big" else "小"


# ---------------------------------------------------------------------------
# 枚举与自检
# ---------------------------------------------------------------------------

def enumerate_all() -> list[tuple[int, int, int]]:
    """枚举全部 216 种结果（有序，便于测试穷举）。"""
    return [(a, b, c) for a in range(1, 7) for b in range(1, 7) for c in range(1, 7)]


def verify_math() -> dict[str, int]:
    """穷举 216 种结果，返回各玩法实际计数。

    用于单元测试断言常量表未被写错。不满足预期时抛 AssertionError。
    """
    counts = {SHUNZI: 0, BAOZI: 0, OTHER: 0}
    for roll in enumerate_all():
        counts[classify(roll)] += 1

    assert counts[SHUNZI] == HIT_COUNT[SHUNZI], (
        f"顺子组合数常量错误: 实际 {counts[SHUNZI]}, 声明 {HIT_COUNT[SHUNZI]}"
    )
    assert counts[BAOZI] == HIT_COUNT[BAOZI], (
        f"豹子组合数常量错误: 实际 {counts[BAOZI]}, 声明 {HIT_COUNT[BAOZI]}"
    )
    assert sum(counts.values()) == TOTAL_OUTCOMES, "组合总数不等于 216"
    return counts


def return_rate_table() -> list[dict[str, object]]:
    """给页面用的返还率表。"""
    rows: list[dict[str, object]] = []
    for key in (SHUNZI, BAOZI):
        rows.append(
            {
                "play": "顺子" if key == SHUNZI else "豹子",
                "hits": f"{HIT_COUNT[key]}/{TOTAL_OUTCOMES}",
                "prob": f"{PROB[key] * 100:.3f}%",
                "payout": PAYOUT[key],
                "fair": round(FAIR_PAYOUT[key], 2),
                "return_rate": f"{RETURN_RATE[key] * 100:.2f}%",
                "house_edge": f"{HOUSE_EDGE[key] * 100:.2f}%",
            }
        )
    return rows


def expected_value(bet: float, play: str) -> float:
    """单注期望净收益（负数即亏损）。

    Args:
        bet: 单注金额。
        play: ``"shunzi"`` 或 ``"baozi"``。

    Returns:
        期望净收益 = bet × 返还率 − bet。
    """
    if play not in RETURN_RATE:
        raise ValueError(f"未知玩法: {play!r}")
    return bet * RETURN_RATE[play] - bet


def best_play(candidates: Iterable[str]) -> str | None:
    """在候选玩法中挑返还率最高的一个（豹子 91.67% > 顺子 86.67%）。

    两者返还率都小于 1，所以"最优"只意味着亏得慢一些，不意味着能盈利。
    """
    valid = [c for c in candidates if c in RETURN_RATE]
    if not valid:
        return None
    return max(valid, key=lambda k: RETURN_RATE[k])

"""遗漏统计与下注建议生成层。

这一层要回答的问题只有一个：**"基于历史开奖，现在该不该下、下哪个玩法、下多少"**。
它不联网、不下注、不发帖，只输出一个纯数据结构，由上层决定是否执行。

关于"智能分析"的诚实说明
----------------------
需求文档第三节把"智能分析"列为核心功能，但只给了指标名词（遗漏、冷热、回归），
没给计算定义。这里必须把一件事说清楚，并且写进代码常量而不是只写在文档里：

    三颗骰子每局独立，历史开奖不改变下一局的概率。
    顺子真实概率 24/216 = 11.111%，赔率 7.8，返还率 86.67%；
    豹子真实概率 6/216 = 2.778%，赔率 33，返还率 91.67%。

所以"遗漏 N 期"不代表"该出了"。遗漏回归是赌徒谬误，不是策略。
本模块保留遗漏统计，是因为需求要展示它、也因为用户可能想看；
但 :data:`DISCLAIMER` 会随每一条建议一起返回，上层必须把它带进**页面**与
``/stats`` 接口；通知正文（:func:`format_notice`）按用户要求不再重复这段声明，
只保留一句结论式的「期望净收益为负」。

为什么不实现马丁格尔
------------------
"遗漏越久加倍下注"是最常见的错误实现：它在有限资金下必然爆仓，
且完全不改变负期望。本模块金额固定区间随机（默认 500-1000），不随遗漏倍数放大。

触发规则（本模块自行定稿，不依赖外部拍脑袋的阈值）
--------------------------------------------------
1. 样本门槛：窗口内局数不足 :data:`DEFAULT_MIN_SAMPLE` 时一律 ``skip``。
   薄样本算出来的命中率没有参考价值，不据此出手。
2. 平均等待期：几何分布下，相邻两次命中之间的平均未命中局数为
   ``(1 - p) / p``。顺子 p=24/216 → 8 期；豹子 p=6/216 → 35 期。
   :data:`DEFAULT_MISS_THRESHOLD` 由公式算出，不再是手工填写的数字。
3. 触发：当前遗漏 ≥ 该玩法的平均等待期（可由配置显式覆盖）。
4. 择优：多个玩法同时触发时，按「当前遗漏 / 平均等待期」的比值最大者出手，
   比值相同才按返还率更高者（豹子）出手。这样选择真正用到了观测数据，
   而不是每次都固定给豹子。
5. 上述规则只是**参与节奏**，不是"提高胜率"的方法；概率每局独立且期望为负，
   这一点由 :data:`DISCLAIMER` 在页面与 ``/stats`` 接口完整呈现，
   每条建议的 ``disclaimer`` 字段也原样携带，只是不再拼进通知正文。
"""

from __future__ import annotations

import random
from typing import Any, Callable, Iterable, Sequence

from . import dice

# ---------------------------------------------------------------------------
# 风险声明（单一来源：页面卡片、/stats 接口、suggest() 返回值的 disclaimer 字段）
# 注意：DISCLAIMER 不进入通知正文，见 format_notice 的说明。
# ---------------------------------------------------------------------------

DISCLAIMER = (
    "【负期望提示】本玩法是站点内魔力娱乐，参与的是魔力点数，不涉及资金、不可兑换现金。"
    "顺子返还率 {shunzi_rr}、豹子返还率 {baozi_rr}，两者均低于 100%，"
    "长期反复参与的魔力期望为负（每投入 100 魔力，顺子期望回收 {shunzi_rr} 魔力、"
    "豹子期望回收 {baozi_rr} 魔力）。三颗骰子每局独立，历史遗漏不改变下一局概率，"
    "「遗漏回归」是赌徒谬误，不构成任何盈利依据。本插件只做统计与建议，"
    "是否参与、是否开启自动执行由你自行决定并自行承担后果。"
).format(
    shunzi_rr=f"{dice.RETURN_RATE[dice.SHUNZI] * 100:.2f}%",
    baozi_rr=f"{dice.RETURN_RATE[dice.BAOZI] * 100:.2f}%",
)

#: 官方插件仓明令禁止赌博类插件，此句用于页面与 README，原文引用不得改写。
MARKET_BAN_NOTE = (
    "MoviePilot 官方插件仓提交规则原文："
    "「请勿开发用于破解 MoviePilot 用户认证，或提供色情、赌博等违法违规内容的插件。」"
    "本玩法虽为站点内魔力娱乐、不涉及资金，但带有竞猜性质，仍按禁令处理："
    "不提交官方市场，仅供自建仓库自用。"
)

#: 玩法中文名
PLAY_NAMES: dict[str, str] = {
    dice.SHUNZI: "顺子",
    dice.BAOZI: "豹子",
}

#: 建议动作
ACTION_BET = "bet"
ACTION_SKIP = "skip"


# ---------------------------------------------------------------------------
# 默认参数
# ---------------------------------------------------------------------------

#: 单注金额区间（需求文档：500-1000 随机整数）
DEFAULT_MIN_BET = 500
DEFAULT_MAX_BET = 1000

#: 统计窗口：只统计最近 N 局（0 表示全部）
DEFAULT_WINDOW = 300

#: 出手所需的最小样本量；低于此值不给任何建议
DEFAULT_MIN_SAMPLE = 120


def expected_miss(play: str) -> int:
    """平均等待期 ``(1-p)/p``，向上取整。

    几何分布下两次命中之间平均会经历 ``(1-p)/p`` 次未命中。
    顺子 → 8 期，豹子 → 35 期。这是**期望值**，不是"到期必出"的倒计时。
    """
    prob = float(dice.PROB.get(play) or 0.0)
    if prob <= 0:
        return 0
    return max(1, int((1.0 - prob) / prob + 0.9999))


#: 默认触发阈值，由平均等待期推导（顺子 8、豹子 35）。
#: 配置 ``miss_threshold`` 可显式覆盖；不配置时使用本推导值。
DEFAULT_MISS_THRESHOLD: dict[str, int] = {
    dice.SHUNZI: expected_miss(dice.SHUNZI),
    dice.BAOZI: expected_miss(dice.BAOZI),
}


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


def _roll_of(record: dict[str, Any]) -> str:
    """从历史记录里取该局玩法。优先用已存字段，否则按点数现算。"""
    play = record.get("play")
    if play in (dice.SHUNZI, dice.BAOZI, dice.OTHER):
        return str(play)
    roll = record.get("roll")
    if isinstance(roll, (list, tuple)) and len(roll) == 3:
        return dice.classify(roll)
    raise ValueError(f"历史记录缺少可判定的开奖数据: {record!r}")


def _play_series(history: Sequence[dict[str, Any]], play: str, window: int) -> list[bool]:
    """取某玩法在窗口内的命中序列，**按时间正序**（最旧 → 最新）。

    历史记录统一约定为按时间倒序存放（最新在前，与站点列表页一致），
    这里先翻正，再截窗口尾部（即最近的 N 局）。
    """
    plays = [_roll_of(r) for r in history]
    plays.reverse()
    if window and window > 0:
        plays = plays[-window:]
    return [p == play for p in plays]


def compute_stats(
    history: Sequence[dict[str, Any]],
    window: int = DEFAULT_WINDOW,
) -> dict[str, dict[str, Any]]:
    """计算各玩法的遗漏与命中统计。

    Args:
        history: 历史开奖记录，**最新在前**。每项至少含 ``play`` 或 ``roll``。
        window: 统计窗口，``0`` 表示全部。

    Returns:
        形如 ``{"shunzi": {...}, "baozi": {...}}``，每个玩法含：

        - ``total``: 窗口内局数
        - ``hits``: 命中次数
        - ``rate``: 实际命中率（0-1）
        - ``theory``: 理论概率
        - ``current_miss``: 当前连续遗漏期数
        - ``max_miss``: 窗口内历史最大连续遗漏
        - ``last_hit_index``: 距最近一次命中的局数（未命中过则为 ``None``）

    说明：``current_miss`` 只描述"已经连续多少期没出"，**不是**"还有多少期必出"。
    """
    stats: dict[str, dict[str, Any]] = {}
    for play in (dice.SHUNZI, dice.BAOZI):
        series = _play_series(history, play, window)
        total = len(series)
        hits = sum(1 for hit in series if hit)

        current_miss = 0
        for hit in reversed(series):
            if hit:
                break
            current_miss += 1

        max_miss = 0
        run = 0
        for hit in series:
            if hit:
                run = 0
            else:
                run += 1
                max_miss = max(max_miss, run)

        last_hit_index: int | None = None
        for offset, hit in enumerate(reversed(series)):
            if hit:
                last_hit_index = offset
                break

        stats[play] = {
            "play": play,
            "name": PLAY_NAMES[play],
            "total": total,
            "hits": hits,
            "rate": (hits / total) if total else 0.0,
            "theory": dice.PROB[play],
            "current_miss": current_miss,
            "max_miss": max_miss,
            "last_hit_index": last_hit_index,
            "return_rate": dice.RETURN_RATE[play],
        }
    return stats


def summarize(history: Sequence[dict[str, Any]], window: int = DEFAULT_WINDOW) -> dict[str, Any]:
    """给页面用的汇总：样本量、各玩法统计、理论对照、风险声明。

    页面必须显示 ``sample_size``，让用户自己判断"样本是否够看"——
    局数很少时的命中率没有任何参考价值。
    """
    stats = compute_stats(history, window)
    sample_size = stats[dice.SHUNZI]["total"]
    return {
        "sample_size": sample_size,
        "window": window,
        "stats": stats,
        "table": dice.return_rate_table(),
        "disclaimer": DISCLAIMER,
        "ban_note": MARKET_BAN_NOTE,
        "sample_hint": (
            "样本不足，统计仅供参考"
            if sample_size < 50
            else "样本量尚可，但历史命中率不代表未来概率"
        ),
    }


# ---------------------------------------------------------------------------
# 金额
# ---------------------------------------------------------------------------


def pick_amount(
    min_bet: int = DEFAULT_MIN_BET,
    max_bet: int = DEFAULT_MAX_BET,
    rand_int: Callable[[int, int], int] | None = None,
) -> int:
    """在区间内取随机整数金额。

    区间非法时自动纠正（交换上下界），并保证至少为 1。
    金额**不随遗漏期数放大**——拒绝马丁格尔，见模块 docstring。
    """
    low, high = int(min_bet), int(max_bet)
    if low > high:
        low, high = high, low
    low = max(1, low)
    high = max(low, high)
    if low == high:
        return low
    draw = rand_int or random.SystemRandom().randint
    return int(draw(low, high))


# ---------------------------------------------------------------------------
# 建议
# ---------------------------------------------------------------------------


def suggest(
    history: Sequence[dict[str, Any]],
    *,
    window: int = DEFAULT_WINDOW,
    enabled_plays: Iterable[str] = (dice.SHUNZI, dice.BAOZI),
    miss_threshold: dict[str, int] | None = None,
    min_bet: int = DEFAULT_MIN_BET,
    max_bet: int = DEFAULT_MAX_BET,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    rand_int: Callable[[int, int], int] | None = None,
) -> dict[str, Any]:
    """生成一条下注建议（不执行）。

    Args:
        history: 历史开奖记录，最新在前。
        window: 统计窗口。
        enabled_plays: 允许下注的玩法集合。
        miss_threshold: 各玩法触发所需的最小当前遗漏期数。
        min_bet / max_bet: 金额区间。
        min_sample: 出手所需最小样本量，样本不足一律 ``skip``。
        rand_int: 注入随机源，便于测试复现。

    Returns:
        建议字典，必含：

        - ``action``: ``"bet"`` 或 ``"skip"``
        - ``play``: 玩法（``skip`` 时为 ``None``）
        - ``amount``: 金额（``skip`` 时为 ``0``）
        - ``reason``: 人类可读的理由
        - ``return_rate``: 该玩法返还率（``skip`` 时为 ``None``）
        - ``expected_net``: 该注的期望净收益（负数）
        - ``stats``: 当期统计快照
        - ``disclaimer``: 风险声明原文，供页面与 ``/stats`` 接口使用（不进通知正文）

    决策顺序（两者同时满足时只出一注）：
        1. 样本量不足 ``min_sample`` 直接 ``skip``；
        2. 过滤掉未启用的玩法；
        3. 过滤掉当前遗漏未达阈值的玩法（阈值默认由平均等待期推导）；
        4. 剩余候选取「遗漏 / 平均等待期」比值最大者，比值相同取返还率更高者；
        5. 无候选则 ``skip``。
    """
    thresholds = dict(DEFAULT_MISS_THRESHOLD)
    if miss_threshold:
        thresholds.update(miss_threshold)

    stats = compute_stats(history, window)
    sample_size = stats[dice.SHUNZI]["total"]
    if sample_size < max(1, int(min_sample)):
        return {
            "action": ACTION_SKIP,
            "play": None,
            "amount": 0,
            "reason": (
                f"样本不足：窗口内仅 {sample_size} 局，"
                f"低于出手门槛 {max(1, int(min_sample))} 局，不据薄样本出手"
            ),
            "return_rate": None,
            "expected_net": 0.0,
            "stats": stats,
            "disclaimer": DISCLAIMER,
            "sample_size": sample_size,
        }

    allow = [p for p in (dice.SHUNZI, dice.BAOZI) if p in set(enabled_plays)]

    qualified: list[str] = []
    skipped_reasons: list[str] = []
    for play in allow:
        info = stats[play]
        need = int(thresholds.get(play, 0))
        if info["current_miss"] >= need:
            qualified.append(play)
        else:
            skipped_reasons.append(
                f"{PLAY_NAMES[play]}当前遗漏 {info['current_miss']} 期，未达阈值 {need} 期"
            )

    if not qualified:
        reason = "无玩法满足触发条件"
        if skipped_reasons:
            reason = "；".join(skipped_reasons)
        return {
            "action": ACTION_SKIP,
            "play": None,
            "amount": 0,
            "reason": reason,
            "return_rate": None,
            "expected_net": 0.0,
            "stats": stats,
            "disclaimer": DISCLAIMER,
            "sample_size": stats[dice.SHUNZI]["total"],
        }

    ratios = {
        p: float(stats[p]["current_miss"]) / max(1, expected_miss(p))
        for p in qualified
    }
    best_ratio = max(ratios.values())
    tied = [p for p in qualified if ratios[p] >= best_ratio - 1e-9]
    chosen = dice.best_play(tied)
    if chosen is None:  # 理论上不可达：qualified 只会来自两个已知玩法
        return {
            "action": ACTION_SKIP,
            "play": None,
            "amount": 0,
            "reason": "候选玩法均无已知返还率",
            "return_rate": None,
            "expected_net": 0.0,
            "stats": stats,
            "disclaimer": DISCLAIMER,
            "sample_size": stats[dice.SHUNZI]["total"],
        }

    amount = pick_amount(min_bet, max_bet, rand_int)
    info = stats[chosen]
    reason = (
        f"{PLAY_NAMES[chosen]}当前遗漏 {info['current_miss']} 期，"
        f"平均等待期 {expected_miss(chosen)} 期，"
        f"比值 {ratios[chosen]:.2f}（阈值 {int(thresholds.get(chosen, 0))} 期）；"
        f"窗口内 {info['total']} 局命中 {info['hits']} 局"
        f"（实际 {info['rate'] * 100:.2f}% / 理论 {info['theory'] * 100:.3f}%）；"
        f"返还率 {dice.RETURN_RATE[chosen] * 100:.2f}%，期望净收益为负"
    )
    if len(qualified) > 1:
        others = [PLAY_NAMES[p] for p in qualified if p != chosen]
        reason += (
            f"；同时触发的 {'、'.join(others)} 遗漏比值不占优，"
            f"本注只出 {PLAY_NAMES[chosen]}"
        )

    return {
        "action": ACTION_BET,
        "play": chosen,
        "play_name": PLAY_NAMES[chosen],
        "amount": amount,
        "bet_text": f"{PLAY_NAMES[chosen]} {amount}",
        "reason": reason,
        "return_rate": dice.RETURN_RATE[chosen],
        "expected_net": dice.expected_value(amount, chosen),
        "stats": stats,
        "disclaimer": DISCLAIMER,
        "sample_size": info["total"],
    }


def format_notice(result: dict[str, Any]) -> str:
    """把建议格式化成通知正文。

    这里**不再拼接** :data:`DISCLAIMER`。原因：同一条百余字的声明每轮推送一次，
    会被读成噪音而直接略过，反而削弱它本来要起的提示作用；真正的守门位置是三处
    必看的地方——插件页面「风险声明」卡片、``/stats`` 接口的 ``disclaimer`` 字段、
    以及每条建议自带的 ``disclaimer`` 键（页面与上层随时可取原值）。

    通知里仍保留「期望净收益为负」这半句结论，因为它和下注金额出现在同一行，
    是最不可能被忽略的位置。
    """
    head = "【逮顺捉豹】"
    if result.get("action") == ACTION_SKIP:
        return f"{head}本轮不出手：{result.get('reason', '')}"
    return (
        f"{head}建议 {result.get('bet_text', '')}"
        f"（返还率 {float(result.get('return_rate') or 0) * 100:.2f}%，"
        f"期望净收益 {float(result.get('expected_net') or 0):+.2f} 魔力）\n"
        f"理由：{result.get('reason', '')}"
    )

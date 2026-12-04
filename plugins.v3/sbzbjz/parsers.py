"""站点页面解析层。

**默认正则已按 HDSky 真实页面取样校准**（标题 `【 大 4,3,4 】`、
评分 `评分总和: -100`、帖子链接 `topicid=86224`），但仍全部外置可配：
站点改版时只改配置，不改代码。

处理原则：

1. 所有匹配规则都是**可配置正则**；默认值来自真实样本，不是"猜的答案"。
2. 匹配失败一律抛 :class:`ParseError`，**绝不返回默认值、绝不静默跳过**。
   上层据此记录失败、发通知、页面标红，而不是拿着猜出来的数字去参与。
3. 不做网络请求、不读写文件、不依赖宿主 —— 输入是字符串，输出是结构体。

为什么用正则而不是 HTML 解析器：插件零第三方依赖（见优化清单第三节），
标准库没有可靠的 HTML 解析器，且站点返回的往往是被压缩/嵌套很深的表格，
正则配合"先剥标签再匹配文本"更稳，也更容易让用户自己改。
"""

from __future__ import annotations

import html
import re
from typing import Iterable

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class ParseError(Exception):
    """页面结构不符合预期。

    Attributes:
        field: 出错的字段名（如 ``dice`` / ``tid`` / ``settle``）。
        pattern: 当时使用的正则。
        sample: 被匹配文本的前 300 字符，便于用户对照真实页面校准。
    """

    def __init__(self, field: str, pattern: str, sample: str, reason: str = "") -> None:
        self.field = field
        self.pattern = pattern
        self.sample = sample
        self.reason = reason
        detail = reason or "未匹配到任何结果"
        super().__init__(
            f"解析失败[{field}]: {detail}；正则={pattern!r}；样本={sample[:300]!r}"
        )


# ---------------------------------------------------------------------------
# 默认规则（仅作起点，必须按真实页面校准）
# ---------------------------------------------------------------------------

#: 帖子链接 → topicid。HDSky 是 NexusPHP：
#: ``forums.php?action=viewtopic&forumid=71&topicid=86224``。
DEFAULT_THREAD_PATTERN = r"topicid=(\d+)"

#: 骰子点数。HDSky 的真实标题格式（已取样）：
#: ``本轮开奖时间: 2026-12-05 06:41:15 【 大 4,3,4 】``
#: 正文另有 ``本轮开奖: 4,3,4 大``。锚定【】避免误抓楼层里的其它数字。
#: 保留通用写法作为备选：r"(?<!\d)([1-6])\s*[,，、\-+·]*\s*([1-6])\s*[,，、\-+·]*\s*([1-6])(?!\d)"
DEFAULT_DICE_PATTERN = r"【\s*[大小]\s*([1-6])\s*[,，]\s*([1-6])\s*[,，]\s*([1-6])\s*】"

#: 机器人结算原文（已取样）：
#: ``[评分] 2026-12-05 06:30:41 - aoqilajiao -100 评分理由:颁奖 评分总和: -100``
#: 必须锚定「评分总和」，否则时间戳里的 ``-05`` 会被误读成输 5 点魔力。
DEFAULT_SETTLE_PATTERN = r"评分总和\s*[:：]\s*([+\-])\s*(\d{1,7})"

#: Unicode 骰子字符 → 点数
DICE_CHARS = {
    "\u2680": "1",
    "\u2681": "2",
    "\u2682": "3",
    "\u2683": "4",
    "\u2684": "5",
    "\u2685": "6",
}


# ---------------------------------------------------------------------------
# 文本清洗
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]{1,2000}>")
_SCRIPT_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"[ \t\r\f\v\u00a0\u3000]+")
_NL_RE = re.compile(r"\n{2,}")


def strip_tags(raw: str) -> str:
    """去掉 script/style 与所有标签，反转义 HTML 实体，压缩空白。

    保留换行（帖子楼层之间靠换行分隔，删掉会让不同楼的内容粘在一起）。
    """
    if not raw:
        return ""
    text = _SCRIPT_RE.sub(" ", raw)
    text = _TAG_RE.sub("\n", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n", text)
    return text.strip()


def normalize_dice_chars(text: str) -> str:
    """把 Unicode 骰子字符替换成数字，便于统一用数字正则匹配。"""
    for char, digit in DICE_CHARS.items():
        if char in text:
            text = text.replace(char, digit)
    return text


def clean(raw: str) -> str:
    """完整清洗：剥标签 + 归一化骰子字符。"""
    return normalize_dice_chars(strip_tags(raw))


# ---------------------------------------------------------------------------
# 编译缓存
# ---------------------------------------------------------------------------

_pattern_cache: dict[str, re.Pattern[str]] = {}


def compile_pattern(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """带缓存的 ``re.compile``，正则写错时抛 ValueError 而非崩溃。"""
    key = f"{flags}|{pattern}"
    cached = _pattern_cache.get(key)
    if cached is not None:
        return cached
    try:
        compiled = re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"正则语法错误: {pattern!r} → {exc}") from exc
    _pattern_cache[key] = compiled
    return compiled


# ---------------------------------------------------------------------------
# 抽取：帖子列表
# ---------------------------------------------------------------------------


def extract_tids(raw_html: str, pattern: str = DEFAULT_THREAD_PATTERN) -> list[int]:
    """从帖子列表页抽出全部 tid，按出现顺序去重。

    Raises:
        ParseError: 一个 tid 都没匹配到。
    """
    if not raw_html:
        raise ParseError("tid", pattern, "", "页面内容为空")
    compiled = compile_pattern(pattern, re.IGNORECASE)
    seen: set[int] = set()
    ordered: list[int] = []
    for match in compiled.finditer(raw_html):
        try:
            tid = int(match.group(1))
        except (IndexError, ValueError):
            continue
        if tid > 0 and tid not in seen:
            seen.add(tid)
            ordered.append(tid)
    if not ordered:
        raise ParseError("tid", pattern, raw_html)
    return ordered


def extract_page_links(raw_html: str, pattern: str) -> list[str]:
    """抽出分页链接（可选，用于判断是否需要继续翻页）。"""
    if not raw_html:
        return []
    compiled = compile_pattern(pattern, re.IGNORECASE)
    return [m.group(0) for m in compiled.finditer(raw_html)]


# ---------------------------------------------------------------------------
# 抽取：骰子点数
# ---------------------------------------------------------------------------


def extract_rolls(raw: str, pattern: str = DEFAULT_DICE_PATTERN) -> list[tuple[int, int, int]]:
    """抽出文本中所有"三颗骰子"组合。

    输入可以是原始 HTML，也可以是已清洗的文本；内部会再清洗一次。

    Raises:
        ParseError: 一个组合都没匹配到。
    """
    text = clean(raw)
    if not text:
        raise ParseError("dice", pattern, "", "清洗后文本为空")
    compiled = compile_pattern(pattern)
    rolls: list[tuple[int, int, int]] = []
    for match in compiled.finditer(text):
        try:
            a, b, c = (int(match.group(i)) for i in (1, 2, 3))
        except (IndexError, ValueError):
            continue
        if all(1 <= x <= 6 for x in (a, b, c)):
            rolls.append((a, b, c))
    if not rolls:
        raise ParseError("dice", pattern, text)
    return rolls


def extract_roll(
    raw: str,
    pattern: str = DEFAULT_DICE_PATTERN,
    *,
    index: int = 0,
) -> tuple[int, int, int]:
    """只取一个组合（默认第一个）。

    Raises:
        ParseError: 匹配不到，或 ``index`` 越界。
    """
    rolls = extract_rolls(raw, pattern)
    if index >= len(rolls):
        raise ParseError(
            "dice",
            pattern,
            clean(raw),
            f"需要第 {index + 1} 个组合，实际只匹配到 {len(rolls)} 个",
        )
    return rolls[index]


# ---------------------------------------------------------------------------
# 抽取：结算盈亏
# ---------------------------------------------------------------------------


def extract_settle(
    raw: str,
    pattern: str = DEFAULT_SETTLE_PATTERN,
) -> tuple[str, int]:
    """从机器人回复中抽出结算盈亏。

    Returns:
        ``("win", 780)`` 或 ``("lose", 500)``。金额取绝对值。

    Raises:
        ParseError: 匹配不到。
    """
    text = clean(raw)
    if not text:
        raise ParseError("settle", pattern, "", "清洗后文本为空")
    compiled = compile_pattern(pattern)
    match = compiled.search(text)
    if not match:
        raise ParseError("settle", pattern, text)
    try:
        sign = match.group(1)
        amount = abs(int(match.group(2)))
    except (IndexError, ValueError) as exc:
        raise ParseError("settle", pattern, text, f"分组取值失败: {exc}") from exc
    return ("win" if sign == "+" else "lose"), amount


def try_extract_settle(
    raw: str,
    pattern: str = DEFAULT_SETTLE_PATTERN,
) -> tuple[str, int] | None:
    """结算可能尚未出现（未开奖），此时返回 None 而不是抛错。

    仅用于"探测是否已开奖"这种允许不存在的场景；
    一旦调用方决定"应该有结算"，就必须用 :func:`extract_settle` 拿硬结果。
    """
    try:
        return extract_settle(raw, pattern)
    except ParseError:
        return None


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def first_int(raw: str, pattern: str) -> int | None:
    """从文本里取第一个整数，取不到返回 None（用于可选字段）。"""
    if not raw:
        return None
    match = compile_pattern(pattern).search(raw)
    if not match:
        return None
    try:
        return int(match.group(1))
    except (IndexError, ValueError):
        return None


def contains_any(text: str, keywords: Iterable[str]) -> bool:
    """文本是否含任一关键词（用于判断某楼是否为机器人回复）。"""
    if not text:
        return False
    return any(k and k in text for k in keywords)


def snippet(raw: str, length: int = 300) -> str:
    """截取样本片段，用于错误信息与页面展示（脱敏前请先过 client.mask）。"""
    text = clean(raw)
    return text[:length]

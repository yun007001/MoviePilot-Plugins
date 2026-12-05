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

#: 骰子点数。HDSky 的真实标题格式（已取样，2026-12-05 实站）：
#:   ``本轮开奖时间: 2026-12-05 06:41:15 【 大 4,3,4 】``
#:   ``本轮开奖时间: 2026-12-05 07:36:39 【 顺子 2,3,4 】``
#:   ``本轮开奖时间: 2026-12-05 07:25:27 【 小 1,1,3 】``
#: 注意【】里的标签可能是 大 / 小 / 顺子 / 豹子——**不只是大/小**。
#: 早期版本只写 ``[大小]``，导致顺子、豹子（本插件核心玩法）永远匹配失败，
#: 这里放宽为任意 1–3 个中文字标签，避免再漏。正文另有 ``本轮开奖: 4,3,4 大``。
#: 保留通用写法作为备选：r"(?<!\d)([1-6])\s*[,，、\-+·]*\s*([1-6])\s*[,，、\-+·]*\s*([1-6])(?!\d)"
DEFAULT_DICE_PATTERN = (
    r"【\s*[\u4e00-\u9fa5]{1,3}\s*([1-6])\s*[,，]\s*([1-6])\s*[,，]\s*([1-6])\s*】"
)

#: 正文兜底格式：``本轮开奖: 4,3,4 大``（数字在前、标签在后）。
#: 标题【】缺失时（个别帖子正文先于标题更新）用它兜底。
DEFAULT_DICE_BODY_PATTERN = (
    r"本轮开奖\s*[:：]\s*([1-6])\s*[,，]\s*([1-6])\s*[,，]\s*([1-6])"
)

#: 形如「【 大 2,3,4 】」的结果样式，用来区分「尚未开奖」与「格式变了」。
#: 页面里有这种样式、主正则却没解析出来 → 真·解析失败；
#: 页面里完全没有 → 只是还没开奖。
DICE_RESULT_SHAPE_PATTERN = (
    r"【[^】]{0,8}[1-6]\s*[,，]\s*[1-6]\s*[,，]\s*[1-6][^】]{0,8}】"
)

#: 机器人结算原文（2026-12-05 实站取样，两种形状都出现过）：
#:
#:   ``【评分】 2026-12-05 18:26:45 - aoqilajiao -5000 评分理由:兑奖``
#:   ``【评分】 2026-12-05 06:30:41 - aoqilajiao -100 评分理由:颁奖 评分总和: -100``
#:
#: 早期版本只写 ``评分总和`` 一种，结果是**永远匹配不上**——本站「兑奖」这一路
#: 根本不输出「评分总和」，于是每一笔下注都卡在待结算，面板盈亏恒为 0。
#:
#: 现在两条锚点都认：
#: 1. 金额紧跟「评分理由」之前（``-5000 评分理由:兑奖``）——兑奖用这个；
#: 2. 金额跟在「评分总和」之后（``评分总和: -100``）——颁奖那一版用这个。
#:
#: 每个候选都保持 **(符号)(数字)** 的相邻分组对，:func:`extract_settle` 按对扫描，
#: 因此用户自定义的单 pattern 也照旧可用。绝不能拿时间戳里的 ``-05``（12-05）当金额，
#: 所以两条锚点都必须**紧贴**「评分理由」/「评分总和」，不做宽松匹配。
DEFAULT_SETTLE_PATTERN = (
    r"(?:([+\-])\s*(\d{1,7})\s*评分理由"
    r"|评分总和\s*[:：]\s*([+\-])\s*(\d{1,7}))"
)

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


_ANCHOR_RE = re.compile(
    r"<a\b[^>]*\bhref=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)


def extract_thread_refs(
    raw_html: str,
    pattern: str = DEFAULT_THREAD_PATTERN,
    require_text: str = "本轮开奖",
) -> list[tuple[int, str]]:
    """从列表页抽出 (tid, 标题) 对，**只保留标题含 ``require_text`` 的骰子帖**。

    为什么不能只用 :func:`extract_tids`：掷骰子板块里混着置顶公告、失物认领、
    喜报分享等非骰子帖，以及 ``?topicid=X&page=N`` 这种分页链接。如果见到
    ``topicid=\\d+`` 就抓，会把这些非骰子帖当成骰子帖去请求详情页，解析必然
    失败，白白污染连续失败计数、甚至触发当日停牌。

    真实页面的骰子帖链接长这样（已取样）：
    ``<a href="?action=viewtopic&forumid=71&topicid=86229">本轮开奖时间: ... 【 顺子 2,3,4 】</a>``
    而公告/分页链接的锚文本不是「本轮开奖」，据此过滤。

    Args:
        raw_html: 列表页原始 HTML。
        pattern: 从 href 里取 tid 的正则（默认 ``topicid=(\\d+)``）。
        require_text: 锚文本必须包含的子串；传空串则不过滤。

    Raises:
        ParseError: 一个符合条件的帖子链接都没找到。
    """
    if not raw_html:
        raise ParseError("tid", pattern, "", "页面内容为空")
    compiled = compile_pattern(pattern, re.IGNORECASE)
    seen: set[int] = set()
    refs: list[tuple[int, str]] = []
    for match in _ANCHOR_RE.finditer(raw_html):
        href = match.group(1)
        text = strip_tags(match.group(2)).strip()
        tid_match = compiled.search(href)
        if not tid_match:
            continue
        try:
            tid = int(tid_match.group(1))
        except (IndexError, ValueError):
            continue
        if tid <= 0 or tid in seen:
            continue
        if require_text and require_text not in text:
            continue
        seen.add(tid)
        refs.append((tid, text))
    if not refs:
        raise ParseError("tid", pattern, raw_html, "未找到满足标题条件的帖子链接")
    return refs


def extract_page_links(raw_html: str, pattern: str) -> list[str]:
    """抽出分页链接（可选，用于判断是否需要继续翻页）。"""
    if not raw_html:
        return []
    compiled = compile_pattern(pattern, re.IGNORECASE)
    return [m.group(0) for m in compiled.finditer(raw_html)]


# ---------------------------------------------------------------------------
# 抽取：骰子点数
# ---------------------------------------------------------------------------


def _rolls_with(text: str, pattern: str) -> list[tuple[int, int, int]]:
    compiled = compile_pattern(pattern)
    rolls: list[tuple[int, int, int]] = []
    for match in compiled.finditer(text):
        try:
            a, b, c = (int(match.group(i)) for i in (1, 2, 3))
        except (IndexError, ValueError):
            continue
        if all(1 <= x <= 6 for x in (a, b, c)):
            rolls.append((a, b, c))
    return rolls


def extract_rolls(raw: str, pattern: str = DEFAULT_DICE_PATTERN) -> list[tuple[int, int, int]]:
    """抽出文本中所有"三颗骰子"组合。

    输入可以是原始 HTML，也可以是已清洗的文本；内部会再清洗一次。
    使用默认标题正则匹配不到时，会自动用正文格式（``本轮开奖: 4,3,4 大``）
    兜底再试一次，避免个别帖子标题未更新导致漏抓。

    Raises:
        ParseError: 一个组合都没匹配到。
    """
    text = clean(raw)
    if not text:
        raise ParseError("dice", pattern, "", "清洗后文本为空")
    rolls = _rolls_with(text, pattern)
    if not rolls and pattern == DEFAULT_DICE_PATTERN:
        rolls = _rolls_with(text, DEFAULT_DICE_BODY_PATTERN)
    if not rolls:
        raise ParseError("dice", pattern, text)
    return rolls


def looks_pending(raw: str) -> bool:
    """判断这是不是一个"骰子帖但尚未开奖"的页面。

    真实列表里会出现标题只有时间、还没有【】结果的帖子：
    ``本轮开奖时间: 2026-12-05 07:47:40``。这种帖子不是解析错误，
    只是还没开奖；若当成 ``ST_FAILED`` 会把它永久拉黑，等开奖后反而漏抓。

    判定依据：页面是骰子帖（含「本轮开奖」）且**找不到骰子结果样式**。
    若页面里有「【 大 2,3,4 】」这种结果样式但正则没匹配上，则说明格式变了，
    应作为真·失败暴露出来（此时本函数返回 False，让上层记 ``ST_FAILED``）。
    """
    text = clean(raw)
    if "本轮开奖" not in text:
        return False
    # 不能简单判断「页面里有没有【】」：站点页面上「【公告】」「【新提醒】」这类
    # 方括号到处都是，一旦拿它当「已开奖」信号，未开奖帖就会被误标成 ST_FAILED、
    # 永久拉黑——既抓不到那一局，也永远找不到可下注的帖子（下注目标恒为空）。
    return re.search(DICE_RESULT_SHAPE_PATTERN, text) is None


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


#: 开奖时间：标题/正文里的 ``本轮开奖时间: 2026-12-05 12:55:36``。
#: 这才是**真实开奖时刻**，不能用插件抓取详情页的时间冒充。
_DRAW_TIME_RE = re.compile(
    r"本轮开奖时间\s*[:：]\s*(\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2})"
)


def extract_draw_time(raw: str) -> str | None:
    """从页面文本里抽真实开奖时间字符串，抽不到返回 ``None``。

    Returns:
        ``"2026-12-05 12:55:36"`` 这种不带时区/微秒的本地时间，或 ``None``。
    """
    if not raw:
        return None
    text = clean(raw)
    match = _DRAW_TIME_RE.search(text)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# 抽取：用户条（用户名 / 魔力值）
# ---------------------------------------------------------------------------

#: 用户名：用户条里紧跟在「欢迎回来」后面的第一个 userdetails 链接。
#: 实站（2026-12-05 取样）形如：
#:   ``欢迎回来，<a href="userdetails.php?id=109903" ...>sbz</a> [退出] ...``
_USERNAME_ANCHOR_RE = re.compile(
    r"欢迎回来[，,]?\s*(?:\[\s*)?<a[^>]*userdetails\.php\?id=\d+[^>]*>"
    r"(?:<b>)?\s*([^<]+?)\s*</",
    re.IGNORECASE,
)
#: 兜底：页面里第一个 userdetails 链接的文字（列表页第一处通常就是自己）。
_USERNAME_ANY_RE = re.compile(
    r"userdetails\.php\?id=\d+[\"'][^>]*>(?:<b>)?\s*([^<]+?)\s*</",
    re.IGNORECASE,
)
#: 魔力值：``魔力值 [使用]: 3,877,828.4`` / ``魔力值: [使用]: 3,877,828.4``
#: 标签与数字之间可能夹着 ``[使用]`` 这种链接，用「非数字字符」吞掉再取数字。
_MAGIC_RE = re.compile(r"魔力值[^0-9]{0,40}?([0-9][0-9,，]*\.?[0-9]*)")


def extract_userbar(raw: str) -> dict:
    """从 HDSky 首页/板块页用户条解析「用户名」与「魔力值」。

    Returns:
        ``{"username": str, "magic": float | None, "magic_text": str}``。
        解析不到的字段为空串 / ``None``——**不猜**。

    说明：用户名取「欢迎回来」之后的第一个 ``userdetails.php`` 链接；
    魔力值取「魔力值」标签后、下一个数字（支持千分位逗号与小数）。
    """
    result: dict = {"username": "", "magic": None, "magic_text": ""}
    if not raw:
        return result

    match = _USERNAME_ANCHOR_RE.search(raw) or _USERNAME_ANY_RE.search(raw)
    if match:
        result["username"] = html.unescape(match.group(1)).strip()

    text = clean(raw)
    magic_match = _MAGIC_RE.search(text)
    if magic_match:
        raw_num = magic_match.group(1).replace(",", "").replace("，", "")
        result["magic_text"] = magic_match.group(1).strip()
        try:
            result["magic"] = float(raw_num)
        except ValueError:
            result["magic"] = None
    return result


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
    # 默认正则里写了两条备选锚点（评分理由 / 评分总和），命中哪条取决于站点
    # 用哪个理由结算，所以不能假定固定是 group(1)/group(2)，要按相邻分组对扫描：
    # (符号, 数字) 成对出现，第一对合法的就是答案。
    groups = match.groups()
    for i in range(0, len(groups) - 1, 2):
        sign, digits = groups[i], groups[i + 1]
        if sign not in ("+", "-") or not digits:
            continue
        try:
            amount = abs(int(digits))
        except (TypeError, ValueError) as exc:
            raise ParseError("settle", pattern, text, f"金额取值失败: {exc}") from exc
        return ("win" if sign == "+" else "lose"), amount
    raise ParseError("settle", pattern, text, "匹配到结算行但取不出带符号金额")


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


#: 楼层锚点。NexusPHP 每一楼都有 ``#pid1081842`` 这种回链，用它切楼层最省事：
#: 比去猜 ``<table class="...">`` 的嵌套可靠得多（各站主题改得五花八门）。
_PID_ANCHOR_RE = re.compile(r"#pid(\d{6,})")

#: 分页链接里的页码（``page=1`` / ``&amp;page=2``）。
_PAGE_LINK_RE = re.compile(r"[?&](?:amp;)?page=(\d+)")


def extract_last_page(html: str) -> int:
    """从帖子页里读出**最后一页**的页码（NexusPHP 第一页是 ``page=0``）。

    为什么必须翻页：帖子每页 10 楼，一局下注常有二三十人，我们的回复
    和紧跟着的【评分】都在后面的页。只抓第一页的后果是「楼层 10 个、
    含正文的楼层 0 个」——帖子明明早开奖了，插件却一直报「待开奖」。

    Args:
        html: 帖子页 HTML。

    Returns:
        最大页码；没有分页链接（只有一页）时返回 0。
    """
    if not html:
        return 0
    pages = [int(m.group(1)) for m in _PAGE_LINK_RE.finditer(html)]
    if not pages:
        return 0
    # 防御异常值：正常帖子不会有几百页，超过 200 基本是别的链接里带的数字。
    pages = [p for p in pages if 0 <= p <= 200]
    return max(pages) if pages else 0


def split_floor_blocks(html: str) -> list[str]:
    """把帖子页 HTML 按楼层切开，每块 = 一楼。

    为什么要切：同一个帖子里**别人也会被评分**。2026-12-05 实站帖子 86303
    里 merry59814 押「大 5000」被扣 5000，如果直接在全页抓第一个「评分」，
    就会把别人的输赢记到我们账上——账面看着有盈亏，可实际一分钱都没动。

    Args:
        html: 帖子页原始 HTML。

    Returns:
        楼层块列表（按页面顺序）。找不到 pid 锚点时退回 ``[html]`` 整页一块，
        保证调用方永远拿到可用输入。
    """
    if not html:
        return []
    marks = [m.start() for m in _PID_ANCHOR_RE.finditer(html)]
    if not marks:
        return [html]
    blocks: list[str] = []
    for idx, start in enumerate(marks):
        end = marks[idx + 1] if idx + 1 < len(marks) else len(html)
        blocks.append(html[start:end])
    return blocks


def extract_settle_for_bet(
    raw: str,
    message: str = "",
    pattern: str = DEFAULT_SETTLE_PATTERN,
    username: str = "",
) -> tuple[str, int] | None:
    """只从**我们自己那一楼**里取结算，取不到返回 None。

    定位方式：楼层正文里必须出现本次下注正文（``豹子 602``）；给了 ``username``
    时还要求该楼出现这个用户名，双重确认，避免引用/转述造成的误判。

    Args:
        raw: 帖子页 HTML。
        message: 本次下注原文，例如 ``豹子 602``。
        pattern: 结算正则。
        username: 当前账户名，用于二次确认楼层归属。

    Returns:
        ``("win", 780)`` / ``("lose", 500)``，尚未结算或没找到自己那一楼时为 None。
    """
    body = (message or "").strip()
    if not raw:
        return None
    if not body:
        # 没有下注正文就无法定位楼层，宁可不结算也不猜。
        return None
    variants = bet_text_variants(body)
    for block in split_floor_blocks(raw):
        text = strip_tags(block)
        if not any(v in text for v in variants):
            continue
        if username and username not in text:
            continue
        got = try_extract_settle(block, pattern)
        if got is not None:
            return got
    return None


#: 玩法词的中英文对照。历史记录里同一笔下注既可能是「豹子 958」也可能是
#: 「baozi 958」（早期版本用拼音发帖），匹配楼层时两种写法都要认。
_PLAY_ALIASES: tuple[tuple[str, str], ...] = (
    ("豹子", "baozi"),
    ("顺子", "shunzi"),
    ("大", "da"),
    ("小", "xiao"),
)


def bet_text_variants(text: str) -> set[str]:
    """给出下注正文的等价写法集合，用于在楼层里定位我们的回复。

    只替换**开头**的玩法词，避免「大概」「小时」这类正常用字被误替换。

    Args:
        text: 下注原文，例如 ``豹子 958``。

    Returns:
        等价写法集合（含原文、去掉空格的写法、中英文互换的写法）。
    """
    body = (text or "").strip()
    if not body:
        return set()
    out = {body, body.replace(" ", "")}
    low = body.lower()
    for cn, py in _PLAY_ALIASES:
        if body.startswith(cn):
            swapped = py + body[len(cn):]
            out.add(swapped)
            out.add(swapped.replace(" ", ""))
        if low.startswith(py):
            swapped = cn + body[len(py):]
            out.add(swapped)
            out.add(swapped.replace(" ", ""))
    return {v for v in out if v}


def settle_probe_hint(raw: str, message: str = "") -> str:
    """结算一直不生效时打一行现场证据，避免下一轮继续靠猜。

    Returns:
        一行中文摘要：楼层数、含本次正文的楼层数、【评分】出现次数、
        第一条评分原文、以及命中自己那一楼的结果。
    """
    blocks = split_floor_blocks(raw)
    body = (message or "").strip()
    variants = bet_text_variants(body)
    mine = [b for b in blocks if variants and any(v in strip_tags(b) for v in variants)]
    text = strip_tags(raw)
    marks = text.count("评分")
    sample = ""
    pos = text.find("评分理由")
    if pos >= 0:
        sample = re.sub(r"\s+", " ", text[max(0, pos - 60): pos + 30])
    hit = extract_settle_for_bet(raw, body)
    return (
        f"楼层 {len(blocks)} 个｜含正文「{body}」的楼层 {len(mine)} 个｜"
        f"「评分」出现 {marks} 次｜首个评分片段…{sample or '无'}…｜"
        f"命中自己楼层：{hit if hit else '无'}"
    )


# ---------------------------------------------------------------------------
# 列表页：找出**此刻真正能下注**的那一帖
# ---------------------------------------------------------------------------

#: 列表行里的主题链接（NexusPHP 标准形状）
_ROW_TOPIC_RE = re.compile(r"topicid=(\d+)", re.I)


def parse_open_target(html: str) -> int:
    """从**刚抓下来**的板块列表里，挑出当前唯一还能下注的帖子 id。

    为什么必须现抓列表、而不是复用本轮早些时候扫到的候选：
    2026-12-05 的实测日志是这样的——

        17:51:53 抓列表页（当时 86300 还没开奖）
        17:53:16 抓回复页 86300
        17:54:36 往 86300 回帖 → 「该主题已被锁定」

    帖子是按「本轮开奖时间」到点自动锁的，列表页抓早了三分钟，等到真正
    回帖时它已经锁了。所以下注前必须用**最新列表**重新算目标。

    判定：只看含「本轮开奖」的行；行内**没有**骰子结果样式 = 尚未开奖 =
    正在接受下注（站点一旦开奖就会锁帖并补上 ``【 大 6,4,6 】``）。
    多个候选时取 tid 最大的那个——板块里唯一在收注的就是最新那一帖。
    """
    if not html:
        return 0
    best = 0
    for row in re.split(r"<tr\b", html, flags=re.I):
        if "本轮开奖" not in row:
            continue
        if not looks_pending(row):
            continue  # 已开奖（= 已锁定）
        match = _ROW_TOPIC_RE.search(row)
        if not match:
            continue
        tid = int(match.group(1))
        best = max(best, tid)
    return best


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

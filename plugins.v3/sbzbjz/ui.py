"""逮顺捉豹 —— 详情页 UI 设计系统与渲染层。

本模块把原先堆在 ``Sbzbjz.get_page()`` 里的页面拼装逻辑集中到此，统一管理
设计令牌（色板 / 圆角 / 间距 / 字号 / 公共组件），并对外只暴露一个入口：

    build_page(...) -> List[dict]

返回值是 **MoviePilot V3 合法的组件树**。本模块严格守住以下渲染边界：

* 顶层元素一律 ``{"component": "VCard"}``；
* 只用 ``VCard`` / ``VCardTitle`` / ``VCardText`` 三种 Vuetify 组件；
* ``VCardText`` 内只用 ``html``（内联 style + 基础 HTML）或 ``text``；
* 绝不使用 ``<style>`` / ``<svg>`` / ``<script>`` / ``VTabs`` / 事件绑定 / 外链；
* 所有 ``html`` 合并后恰好含 **2 张 `<table>`**，每张表 ``thead`` 里的 ``<th>``
  数与 ``tbody`` 每行 ``<td>`` 数严格相等（表头与数据共用同一份列定义）；
* 全部用户/站内动态字符串一律 ``html.escape``；
* 明/暗主题双适配：正文 ``color:inherit``，次级文字走 opacity，子容器用
  ``rgba(128,128,128,...)`` 中性半透明，强调色用高颜值现代色板 + 柔底柔边。
"""

from __future__ import annotations

import html
from typing import Any, Dict, List, Optional, Sequence

from . import dice

_esc = html.escape


# ==========================================================================
# 设计令牌（Design Tokens）
# ==========================================================================

class C:
    """现代色板。中国习惯：盈利红、亏损绿。所有色值在白底/深底上均清晰。"""

    WIN = "#ef4444"          # 盈利红
    LOSS = "#10b981"         # 亏损绿
    MAGIC = "#f59e0b"        # 魔力金
    SHUNZI = "#3b82f6"       # 顺子蓝
    BAOZI = "#8b5cf6"        # 豹子紫
    WARN = "#f97316"         # 警示橙
    RUN = "#22c55e"          # 运行绿
    NEUTRAL = "#94a3b8"      # 中性石板灰
    BIG = "#f59e0b"          # 大：暖琥珀
    SMALL = "#0ea5e9"        # 小：冷青蓝


def _soft(hex_color: str, alpha: float) -> str:
    """把 #rrggbb 转成 ``rgba(r,g,b,alpha)``，供柔底/柔边复用。"""
    h = hex_color.lstrip("#")
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        return f"rgba(128,128,128,{alpha})"
    return f"rgba({r},{g},{b},{alpha})"


#: 语义色 → (主色, 柔底, 柔边)
PALETTE: Dict[str, tuple] = {
    "win": (C.WIN, _soft(C.WIN, .12), _soft(C.WIN, .28)),
    "loss": (C.LOSS, _soft(C.LOSS, .12), _soft(C.LOSS, .28)),
    "magic": (C.MAGIC, _soft(C.MAGIC, .13), _soft(C.MAGIC, .32)),
    "shunzi": (C.SHUNZI, _soft(C.SHUNZI, .13), _soft(C.SHUNZI, .30)),
    "baozi": (C.BAOZI, _soft(C.BAOZI, .14), _soft(C.BAOZI, .32)),
    "warn": (C.WARN, _soft(C.WARN, .13), _soft(C.WARN, .30)),
    "run": (C.RUN, _soft(C.RUN, .13), _soft(C.RUN, .30)),
    "big": (C.BIG, _soft(C.BIG, .12), _soft(C.BIG, .28)),
    "small": (C.SMALL, _soft(C.SMALL, .12), _soft(C.SMALL, .28)),
    "neutral": (C.NEUTRAL, "rgba(128,128,128,.10)", "rgba(128,128,128,.20)"),
}

#: 中性子容器（玻璃感）底色 / 边框
GLASS_BG = "rgba(128,128,128,.07)"
GLASS_BG_2 = "rgba(128,128,128,.12)"
GLASS_BORDER = "1px solid rgba(128,128,128,.18)"
NUM = "font-variant-numeric:tabular-nums"

RADIUS_LG = "14px"
RADIUS_MD = "10px"
RADIUS_SM = "8px"

#: 常用复合风格片段（集中复用，避免循环里拼超长冗余 style）
S_LABEL = "font-size:11.5px;letter-spacing:.02em;opacity:.62;font-weight:500"
S_VALUE = f"font-size:20px;font-weight:700;line-height:1.2;{NUM}"
S_CARD = (
    f"flex:1 1 170px;min-width:150px;padding:14px 16px;border-radius:{RADIUS_LG};"
    f"background:{GLASS_BG};border:{GLASS_BORDER};box-sizing:border-box"
)
S_ROW = "display:flex;flex-wrap:wrap;gap:12px"
S_CHIP = (
    "display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;"
    "font-size:11.5px;font-weight:600;line-height:1.5"
)


def _money_color(v: int) -> str:
    """盈亏配色：正红、负绿、零跟随主题色。"""
    if v > 0:
        return C.WIN
    if v < 0:
        return C.LOSS
    return "inherit"


def _pill(text: str, style_key: str = "neutral", *, dot: bool = False) -> str:
    """语义胶囊：柔底 + 主色字 + 可选发光圆点。"""
    fg, bg, _bd = PALETTE.get(style_key, PALETTE["neutral"])
    dot_html = (
        f'<span style="width:7px;height:7px;border-radius:50%;background:{fg};'
        f'box-shadow:0 0 6px {_soft(fg, .8)};display:inline-block"></span>'
        if dot else ""
    )
    return (
        f'<span style="{S_CHIP}background:{bg};color:{fg}">{dot_html}{_esc(text)}</span>'
    )


def _chip(text: str, style_key: str = "neutral") -> str:
    fg, bg, bd = PALETTE.get(style_key, PALETTE["neutral"])
    return (
        f'<span style="display:inline-block;padding:1px 8px;border-radius:6px;'
        f'font-size:11px;font-weight:600;background:{bg};color:{fg};'
        f'border:1px solid {bd}">{_esc(text)}</span>'
    )


# ==========================================================================
# 基础组件：VCard / VCardText
# ==========================================================================

def _card(title: Optional[str], bodies: List[dict], *, title_extra: str = "") -> dict:
    """拼一张 VCard。``title`` 为空则不加 VCardTitle。"""
    content: List[dict] = []
    if title:
        content.append({
            "component": "VCardTitle",
            "props": {"class": "text-subtitle-1 pb-1"},
            "text": title,
        })
    content.extend(bodies)
    return {
        "component": "VCard",
        "props": {"variant": "tonal", "class": "mb-4"},
        "content": content,
    }


def _html(body: str) -> dict:
    return {"component": "VCardText", "html": body}


def _text(body: str) -> dict:
    return {"component": "VCardText", "text": body}


# ==========================================================================
# 点阵骰子（纯 HTML + 内联 CSS）
# ==========================================================================

#: 1-6 点的落位（3x3 网格，位置号 1..9，按行优先）
_PIPS: Dict[int, tuple] = {
    1: (5,),
    2: (1, 9),
    3: (1, 5, 9),
    4: (1, 3, 7, 9),
    5: (1, 3, 5, 7, 9),
    6: (1, 3, 4, 6, 7, 9),
}

_DIE_SIZE = 28
_DOT = 5
_DOT_BIG = 6


def _render_die(value: Any) -> str:
    """画一颗 28×28 的圆角立体白骰子。

    白底（``rgba(255,255,255,.92)``）+ 深色点 ``#1e293b``，1 点与 4 点用经典
    喜庆红 ``#ef4444``。3×3 inline-grid 精确定位点位，亮/暗主题下都是高对比
    的白骰子 + 清脆黑红点。保留 ``title`` 与屏幕可读数字。
    """
    try:
        v = int(value)
    except (TypeError, ValueError):
        return _esc(str(value))
    pips = _PIPS.get(v, ())
    red = v in (1, 4)
    dot_color = C.WIN if red else "#1e293b"
    dot_size = _DOT_BIG if v == 1 else _DOT
    cells = []
    for pos in range(1, 10):
        if pos in pips:
            cells.append(
                f'<span style="width:{dot_size}px;height:{dot_size}px;border-radius:50%;'
                f'background:{dot_color};justify-self:center;align-self:center"></span>'
            )
        else:
            cells.append("<span></span>")
    return (
        f'<span title="{v}" aria-label="{v}" style="display:inline-grid;'
        f'grid-template-columns:repeat(3,1fr);grid-template-rows:repeat(3,1fr);'
        f'width:{_DIE_SIZE}px;height:{_DIE_SIZE}px;padding:3px;box-sizing:border-box;'
        f'border-radius:7px;background:rgba(255,255,255,.92);'
        f'border:1px solid rgba(30,41,59,.18);vertical-align:middle;'
        f'box-shadow:0 1px 2px rgba(15,23,42,.18),inset 0 1px 1px rgba(255,255,255,.9)">'
        + "".join(cells)
        + "</span>"
    )


def _dice_group(roll: Sequence[Any]) -> str:
    try:
        nums = [int(x) for x in roll]
    except (TypeError, ValueError):
        return _esc(str(roll))
    return (
        '<span style="display:inline-flex;gap:4px;vertical-align:middle">'
        + "".join(_render_die(n) for n in nums)
        + "</span>"
    )


def _play_style_key(label: str) -> str:
    return {"顺子": "shunzi", "豹子": "baozi", "大": "big", "小": "small"}.get(label, "neutral")


# ==========================================================================
# 卡片 1：总览看板
# ==========================================================================

def _status_banner(
    *,
    enabled: bool,
    halted: bool,
    halt_reason: str,
    stop_loss_hit: bool,
    take_profit_hit: bool,
    last_err: str,
    pending_total: int,
    unresolved_total: int,
    updated_short: str,
) -> str:
    """顶部状态栏：运行状态胶囊 + 待结算/无法结算胶囊 + 右对齐更新时间。"""
    if not enabled:
        key, txt = "neutral", "未启用"
    elif halted:
        key, txt = "warn", "当日已停止"
    elif stop_loss_hit:
        key, txt = "warn", "止损中·只采集不下注"
    elif take_profit_hit:
        key, txt = "warn", "止盈中·只采集不下注"
    elif last_err:
        key, txt = "warn", "运行中（最近有报错）"
    else:
        key, txt = "run", "运行中"

    parts = [_pill(txt, key, dot=True)]
    if pending_total > 0:
        parts.append(_pill(f"待结算 {pending_total} 笔", "magic"))
    if unresolved_total > 0:
        parts.append(_pill(f"无法结算 {unresolved_total} 笔", "neutral"))
    parts.append(
        f'<span style="margin-left:auto;font-size:12px;opacity:.62;{NUM}">'
        f'最近更新 {_esc(updated_short)}</span>'
    )
    banner = f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">{"".join(parts)}</div>'

    note = ""
    if halted and halt_reason:
        note = f"停盘原因：{halt_reason}"
    elif stop_loss_hit:
        note = "已触及当日止损线，本轮起只采集开奖与结算、不再下注（次日自动恢复）。"
    elif take_profit_hit:
        note = "已触及当日止盈线，本轮起只采集开奖与结算、不再下注（次日自动恢复）。"
    elif last_err:
        note = f"最近错误：{last_err[:160]}"
    if note:
        banner += (
            f'<div style="margin-top:8px;font-size:12px;color:{C.WARN};line-height:1.6">'
            f"{_esc(note)}</div>"
        )
    return banner


def _progress_bar(pct: float, key: str, *, height: int = 8) -> str:
    """纯 CSS 渐变水平进度条。pct 0..100。"""
    fg = PALETTE.get(key, PALETTE["neutral"])[0]
    pct = max(0.0, min(100.0, float(pct)))
    return (
        f'<div style="height:{height}px;border-radius:999px;overflow:hidden;'
        f'background:rgba(128,128,128,.16)">'
        f'<div style="height:100%;width:{pct:.1f}%;border-radius:999px;'
        f'background:linear-gradient(90deg,{_soft(fg, .75)},{fg});'
        f'transition:width .3s ease"></div></div>'
    )


def _kpi_account(username: str, magic_text: str) -> str:
    return (
        f'<div style="{S_CARD}">'
        f'<div style="{S_LABEL}">账户 · 魔力值</div>'
        f'<div style="font-size:15px;font-weight:700;margin-top:4px;'
        f'white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{_esc(username)}</div>'
        f'<div style="font-size:24px;font-weight:800;color:{C.MAGIC};margin-top:2px;{NUM}">'
        f"{_esc(magic_text)}</div>"
        f'<div style="{S_LABEL};margin-top:2px">站点魔力余额</div>'
        "</div>"
    )


def _kpi_today(today: dict) -> str:
    bets = int(today.get("bets") or 0)
    profit = int(today.get("profit") or 0)
    pending = int(today.get("pending") or 0)
    staked = int(today.get("staked") or 0)
    sign = "+" if profit >= 0 else ""
    pending_chip = _pill(f"{pending} 待开奖", "magic") if pending > 0 else ""
    return (
        f'<div style="{S_CARD}">'
        f'<div style="{S_LABEL}">今日实盘盈亏</div>'
        f'<div style="font-size:24px;font-weight:800;margin-top:2px;'
        f'color:{_money_color(profit)};{NUM}">{sign}{profit}'
        f'<span style="font-size:12px;font-weight:500;opacity:.6"> 魔力</span></div>'
        f'<div style="font-size:12px;opacity:.72;margin-top:4px;{NUM}">'
        f"今日已注 {bets} 笔 · 投入 {staked}</div>"
        f'<div style="margin-top:6px">{pending_chip}</div>'
        "</div>"
    )


def _kpi_sample(sample_now: int, bootstrap_size: int) -> str:
    goal = int(bootstrap_size or 0)
    pct = (sample_now / goal * 100.0) if goal > 0 else 100.0
    ready = sample_now >= goal and goal > 0
    if ready:
        sub = _pill("策略已就绪", "run", dot=True)
        bar_key = "run"
    else:
        need = max(0, goal - sample_now)
        sub = _pill(f"积累中，还差 {need} 期", "warn")
        bar_key = "warn"
    return (
        f'<div style="{S_CARD}">'
        f'<div style="{S_LABEL}">样本积累进度</div>'
        f'<div style="font-size:22px;font-weight:800;margin-top:2px;{NUM}">'
        f'{sample_now}<span style="font-size:13px;font-weight:500;opacity:.6"> / '
        f"{goal} 期</span></div>"
        f'<div style="margin-top:8px">{_progress_bar(pct, bar_key)}</div>'
        f'<div style="margin-top:7px">{sub}</div>'
        "</div>"
    )


# ==========================================================================
# 卡片 2：本轮决策建议 & 遗漏热度
# ==========================================================================

def _decision_banner(sug: dict, notice: str) -> str:
    """醒目决策主横幅：左 4px 语义竖条 + 柔和渐变底 + 大字结论 + 依据 chips。"""
    play_name = str(sug.get("play_name") or "").strip()
    amount = sug.get("amount")
    if play_name and amount:
        play = str(sug.get("play") or "")
        key = "baozi" if play == dice.BAOZI else ("shunzi" if play == dice.SHUNZI else "run")
        fg, bg, bd = PALETTE.get(key, PALETTE["run"])
        head = (
            f'<span style="font-size:24px;font-weight:800;line-height:1.2;color:{fg}">'
            f"{_esc(play_name)}</span>"
            f'<span style="font-size:15px;font-weight:600;opacity:.85;{NUM}">'
            f"{_esc(str(amount))} 魔力</span>"
        )
        chips = []
        reason = str(sug.get("reason") or "").strip()
        if reason:
            chips.append(_chip(reason, "neutral"))
        if sug.get("expected_net") is not None:
            try:
                chips.append(_chip(f"期望净收益 {float(sug['expected_net']):+.0f} 魔力", "loss"))
            except (TypeError, ValueError):
                pass
        chips_html = f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:10px">{"".join(chips)}</div>'
        tail = (
            f'<div style="font-size:11.5px;opacity:.62;margin-top:10px">'
            "遗漏 ≠ 会出：骰子每局独立，久未开并不代表更容易开。</div>"
        )
        label = "建议下注"
    else:
        fg, bg, bd = PALETTE["neutral"]
        head = f'<span style="font-size:16px;font-weight:700;opacity:.9">本轮观望</span>'
        chips_html = (
            f'<div style="font-size:13px;line-height:1.7;opacity:.85;margin-top:8px">'
            f"{_esc(notice)}</div>"
        )
        tail = ""
        label = "决策建议"

    return (
        f'<div style="position:relative;border-radius:{RADIUS_MD};overflow:hidden;'
        f'background:linear-gradient(135deg,{bg},{_soft(fg, .03)});'
        f'border:1px solid {bd};padding:14px 16px 14px 18px">'
        f'<div style="position:absolute;left:0;top:0;bottom:0;width:4px;background:{fg}"></div>'
        f'<div style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;'
        f'opacity:.55;font-weight:600;margin-bottom:6px">{label}</div>'
        f'<div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">{head}</div>'
        f"{chips_html}{tail}</div>"
    )


def _miss_heat(label: str, current: int, threshold: int, key: str) -> str:
    """单条遗漏热度：当前遗漏 / 阈值 + 进度百分比 + 超阈值高亮。"""
    threshold = max(1, int(threshold or 1))
    pct = current / threshold * 100.0
    hot = current >= threshold
    fg = PALETTE.get(key, PALETTE["neutral"])[0]
    over = f"+{current - threshold}" if current > threshold else ""
    badge = _pill("已触发", "warn", dot=True) if hot else _pill(f"{pct:.0f}%", "neutral")
    muted = "" if not hot else (
        f'<div style="font-size:11px;color:{C.WARN};margin-top:4px">'
        f"已超阈值 {over} 期（仅作展示，不代表必出）</div>"
    )
    return (
        f'<div style="flex:1 1 210px;min-width:180px">'
        f'<div style="display:flex;align-items:center;justify-content:space-between;'
        f'gap:8px;margin-bottom:6px">'
        f'<span style="font-size:12.5px;font-weight:600;color:{fg}">{_esc(label)}</span>'
        f"{badge}</div>"
        f'<div style="font-size:11.5px;opacity:.7;margin-bottom:5px;{NUM}">'
        f"当前遗漏 {current} 期 / 阈值 {threshold} 期</div>"
        f"{_progress_bar(min(pct, 100.0), 'warn' if hot else key, height=7)}"
        f"{muted}</div>"
    )


def _miss_panel(stats: dict, thresholds: dict) -> str:
    rows = [
        _miss_heat("顺子", int(stats.get(dice.SHUNZI, {}).get("current_miss") or 0),
                   int(thresholds.get(dice.SHUNZI) or 0), "shunzi"),
        _miss_heat("豹子", int(stats.get(dice.BAOZI, {}).get("current_miss") or 0),
                   int(thresholds.get(dice.BAOZI) or 0), "baozi"),
    ]
    return (
        f'<div style="margin-top:14px;padding:12px 14px;border-radius:{RADIUS_MD};'
        f'background:{GLASS_BG};border:{GLASS_BORDER}">'
        f'<div style="font-size:12px;opacity:.62;font-weight:600;margin-bottom:10px">'
        f"遗漏热度 · 距触发下注还差多远</div>"
        f'<div style="display:flex;flex-wrap:wrap;gap:18px">{"".join(rows)}</div>'
        "</div>"
    )


# ==========================================================================
# 卡片 3：周期战绩矩阵
# ==========================================================================

_PERIODS = (("today", "今日"), ("week", "本周"), ("month", "本月"), ("year", "年度"))


def _period_card(name: str, block: dict) -> str:
    bets = int(block.get("bets") or 0)
    profit = int(block.get("profit") or 0)
    staked = int(block.get("staked") or 0)
    wins = int(block.get("wins") or 0)
    losses = int(block.get("losses") or 0)
    settled = wins + losses
    sign = "+" if profit > 0 else ""
    # 回款率：已结算部分的盈亏可视化（含本金口径近似）
    ret_base = staked if staked > 0 else 1
    ret_pct = max(0.0, min(100.0, (staked + profit) / ret_base * 100.0)) if staked else 0.0
    bar_key = "win" if profit > 0 else ("loss" if profit < 0 else "neutral")
    dot = PALETTE[bar_key][0]
    hit_txt = f"胜率 {(wins / settled * 100):.0f}%" if settled else "无结算"
    return (
        f'<div style="{S_CARD};flex:1 1 160px;min-width:150px;padding:12px 14px">'
        f'<div style="display:flex;align-items:center;gap:6px">'
        f'<span style="width:8px;height:8px;border-radius:50%;background:{dot};'
        f'display:inline-block"></span>'
        f'<span style="font-size:12.5px;font-weight:600">{_esc(name)}</span>'
        f'<span style="margin-left:auto">{_pill(f"{bets} 笔", "neutral")}</span></div>'
        f'<div style="font-size:22px;font-weight:800;margin-top:8px;'
        f'color:{_money_color(profit)};{NUM}">{sign}{profit}</div>'
        f'<div style="display:flex;gap:14px;font-size:11.5px;opacity:.72;'
        f'margin-top:6px;{NUM}">'
        f"<span>投入 {staked}</span><span>回款 {staked + profit}</span></div>"
        f'<div style="font-size:11.5px;opacity:.6;margin-top:2px;{NUM}">{_esc(hit_txt)}</div>'
        f'<div style="margin-top:8px">{_progress_bar(ret_pct, bar_key, height=4)}</div>'
        "</div>"
    )


# ==========================================================================
# 卡片 4：近期开奖走势
# ==========================================================================

def _trend_strip(history: Sequence[dict]) -> str:
    """最近最多 100 期色块条（旧→新），右侧极简图例。"""
    recent = list(history[:100])
    recent.reverse()  # 旧 → 新
    blocks = []
    for rec in recent:
        roll = rec.get("roll") or []
        try:
            nums = [int(x) for x in roll]
            label = dice.label_of(nums)
        except Exception:
            label = "其他"
            nums = []
        key = _play_style_key(label)
        fg, bg, bd = PALETTE.get(key, PALETTE["neutral"])
        tid = str(rec.get("tid") or "")
        title = f"#{tid} {('·'.join(str(n) for n in nums))} {label}".strip()
        blocks.append(
            f'<span title="{_esc(title)}" style="flex:0 0 auto;width:14px;height:22px;'
            f'border-radius:4px;background:{bg};border:1px solid {bd}"></span>'
        )
    strip = (
        f'<div style="display:flex;gap:3px;overflow-x:auto;padding-bottom:4px">'
        f'{"".join(blocks) if blocks else "<span style=opacity:.6>暂无走势</span>"}</div>'
    )
    legend = (
        f'<div style="display:flex;gap:10px;font-size:11px;opacity:.7;margin-top:8px">'
        f'<span style="display:inline-flex;align-items:center;gap:4px">'
        f'<span style="width:10px;height:10px;border-radius:3px;background:{PALETTE["neutral"][1]};'
        f'border:1px solid {PALETTE["neutral"][2]}"></span>普通</span>'
        f'<span style="display:inline-flex;align-items:center;gap:4px">'
        f'<span style="width:10px;height:10px;border-radius:3px;background:{PALETTE["shunzi"][1]};'
        f'border:1px solid {PALETTE["shunzi"][2]}"></span>顺子</span>'
        f'<span style="display:inline-flex;align-items:center;gap:4px">'
        f'<span style="width:10px;height:10px;border-radius:3px;background:{PALETTE["baozi"][1]};'
        f'border:1px solid {PALETTE["baozi"][2]}"></span>豹子</span>'
        f'<span style="margin-left:auto;opacity:.55">左旧 → 右新</span>'
        "</div>"
    )
    return (
        f'<div style="margin-bottom:12px">{strip}{legend}</div>'
    )


def _recent_row(rec: dict) -> str:
    roll = rec.get("roll") or []
    at = str(rec.get("at") or rec.get("time") or "")
    tid = str(rec.get("tid") or "")
    try:
        nums = [int(x) for x in roll]
        label = dice.label_of(nums)
        total = sum(nums)
    except Exception:
        label, total = "其他", 0
    key = _play_style_key(label)
    badge = _chip(label, key) if label in ("顺子", "豹子") else _chip(label, key)
    size_txt = "大" if total >= 11 else "小"
    size_key = "big" if size_txt == "大" else "small"
    return (
        f'<div style="display:flex;align-items:center;gap:10px;padding:7px 0;'
        f'border-bottom:1px solid rgba(128,128,128,.12)">'
        f'<div style="min-width:126px;font-size:12px;opacity:.72;{NUM}">{_esc(at)}</div>'
        f'<div>{_dice_group(roll)}</div>'
        f'<span style="font-size:12px;opacity:.8;{NUM}">和 {total}</span>'
        f'<span>{_chip(size_txt, size_key)}</span>'
        f'<span>{badge}</span>'
        f'<div style="margin-left:auto;font-size:12px;opacity:.55;{NUM}">#{_esc(tid)}</div>'
        "</div>"
    )


def _recent_panel(history: Sequence[dict]) -> str:
    rows = [_recent_row(rec) for rec in history[:50]]
    body = "".join(rows) if rows else (
        f'<div style="opacity:.6;font-size:13px;padding:8px 0">暂无开奖记录</div>'
    )
    return _trend_strip(history) + body


# ==========================================================================
# 表格（两张，共用一份列定义）
# ==========================================================================

_TH = f"padding:8px 10px;text-align:right;white-space:nowrap;font-weight:600;font-size:12px;background:{GLASS_BG_2}"
_TH0 = f"padding:8px 10px;text-align:left;white-space:nowrap;font-weight:600;font-size:12px;background:{GLASS_BG_2}"
_TD = f"padding:7px 10px;text-align:right;white-space:nowrap;font-size:12.5px;{NUM}"
_TD0 = f"padding:7px 10px;text-align:left;white-space:nowrap;font-size:12.5px;{NUM}"


def _build_table(headers: Sequence[str], rows: Sequence[Sequence[Any]], *,
                 first_cells: Optional[Sequence[str]] = None) -> str:
    """通用表格。表头与数据共用同一份列定义，含 ``text-align:right`` 与 ``text-align:left``。

    ``first_cells`` 可为每行第一列提供预渲染的 HTML（如带彩色语义圆点的玩法名），
    其余列统一 ``_esc``。
    """
    head = "".join(
        f'<th scope="col" style="{_TH0 if i == 0 else _TH}">{_esc(h)}</th>'
        for i, h in enumerate(headers)
    )
    body_rows = []
    for idx, row in enumerate(rows):
        cells = []
        for i, v in enumerate(row):
            if i == 0 and first_cells is not None and idx < len(first_cells):
                cells.append(f'<td style="{_TD0}">{first_cells[idx]}</td>')
            else:
                cells.append(f'<td style="{_TD if i else _TD0}">{_esc(str(v))}</td>')
        body_rows.append("<tr>" + "".join(cells) + "</tr>")
    body = "".join(body_rows)
    return (
        f'<div style="overflow-x:auto;border-radius:{RADIUS_MD};'
        f'border:1px solid rgba(128,128,128,.18)">'
        '<table style="width:100%;border-collapse:collapse;table-layout:auto">'
        f"<thead><tr>{head}</tr></thead>"
        f"<tbody>{body}</tbody></table></div>"
    )


def _dot_name(name: str, key: str) -> str:
    fg = PALETTE.get(key, PALETTE["neutral"])[0]
    return (
        f'<span style="display:inline-flex;align-items:center;gap:6px">'
        f'<span style="width:8px;height:8px;border-radius:50%;background:{fg};'
        f'display:inline-block"></span>{_esc(name)}</span>'
    )


def _stat_table(summary: dict, thresholds: dict) -> str:
    headers = ["玩法", "样本", "命中", "实际命中率", "理论概率", "当前遗漏", "最大遗漏"]
    rows: List[List[Any]] = []
    first_cells: List[str] = []
    for key in (dice.SHUNZI, dice.BAOZI):
        row = (summary.get("stats") or {}).get(key) or {}
        miss = int(row.get("current_miss") or 0)
        need = int(thresholds.get(key) or 0)
        miss_txt = f"{miss} 期" + (" ⚠" if need and miss >= need else "")
        first_cells.append(_dot_name(row.get("name") or "", key))
        rows.append([
            row.get("name") or "",
            int(row.get("total") or 0),
            int(row.get("hits") or 0),
            f'{float(row.get("rate") or 0) * 100:.2f}%',
            f'{float(row.get("theory") or 0) * 100:.2f}%',
            miss_txt,
            f'{int(row.get("max_miss") or 0)} 期',
        ])
    return _build_table(headers, rows, first_cells=first_cells)


def _rate_table(summary: dict) -> str:
    headers = ["玩法", "中奖组合", "概率", "赔率", "公平赔率", "返还率", "庄家优势"]
    rows: List[List[Any]] = []
    first_cells: List[str] = []
    name_key = {"顺子": "shunzi", "豹子": "baozi"}
    for row in summary.get("table") or []:
        play = row.get("play") or ""
        first_cells.append(_dot_name(play, name_key.get(play, "neutral")))
        rows.append([
            play,
            row.get("hits") or "",
            row.get("prob") or "",
            row.get("payout") or "",
            row.get("fair") or "",
            row.get("return_rate") or "",
            row.get("house_edge") or "",
        ])
    return _build_table(headers, rows, first_cells=first_cells)


# ==========================================================================
# 卡片 7：风险声明
# ==========================================================================

def _risk_card(disclaimer: str, ban_note: str) -> str:
    fg, bg, bd = PALETTE["warn"]
    return (
        f'<details style="border:1px solid {bd};border-radius:{RADIUS_MD};'
        f'background:{bg};padding:12px 14px">'
        f'<summary style="cursor:pointer;font-size:13px;font-weight:600;color:{fg}">'
        "理性提示与风险声明（点击展开）</summary>"
        f'<div style="font-size:12.5px;line-height:1.85;opacity:.85;max-width:68ch;'
        f'margin-top:10px;white-space:pre-wrap">{_esc(disclaimer)}</div>'
        f'<div style="font-size:12px;line-height:1.8;opacity:.7;max-width:68ch;'
        f'margin-top:10px;padding-top:10px;border-top:1px dashed rgba(128,128,128,.3);'
        f'white-space:pre-wrap">{_esc(ban_note)}</div>'
        "</details>"
    )


# ==========================================================================
# 空状态
# ==========================================================================

def _empty_hint(text: str) -> str:
    return (
        f'<div style="padding:14px;border-radius:{RADIUS_MD};background:{GLASS_BG};'
        f'border:{GLASS_BORDER};font-size:13px;opacity:.72;line-height:1.7">'
        f"{_esc(text)}</div>"
    )


# ==========================================================================
# 入口：build_page
# ==========================================================================

def build_page(
    *,
    history: Sequence[dict],
    summary: dict,
    state: dict,
    profile: dict,
    periods: dict,
    last_result: dict,
    thresholds: dict,
    min_sample: int,
    bootstrap_size: int,
    stop_loss: int,
    take_profit: int,
    enabled: bool,
    last_error: str,
) -> List[dict]:
    """渲染详情页，返回 V3 合法的 VCard 列表（7 张卡片 + 空状态兜底）。

    所有入参都做了防御性容错——空数据 / 未拉取历史 / 停盘 / 风控 / 缺账户
    等边界情况都能渲染出优雅的空状态，绝不抛异常。
    """
    history = list(history or [])
    summary = summary or {}
    state = state or {}
    profile = profile or {}
    periods = periods or {}
    last_result = last_result or {}
    thresholds = thresholds or {}

    # ---- 顶部状态区所需事实 ----
    day_block = state.get("day") or {}
    halted = bool(day_block.get("halted"))
    halt_reason = str(day_block.get("halt_reason") or "")
    pending_total = int(state.get("pending_settle") or 0)
    unresolved_total = int(state.get("unresolved") or 0)
    last_err = str(state.get("last_error") or last_error or "")
    updated = str(state.get("updated_at") or "")
    upd_short = updated[11:16] if len(updated) >= 16 else (updated or "—")

    today = periods.get("today") or {}
    today_profit = int(today.get("profit") or 0)
    _sl = int(stop_loss or 0)
    _tp = int(take_profit or 0)
    stop_loss_hit = _sl > 0 and today_profit <= -abs(_sl)
    take_profit_hit = _tp > 0 and today_profit >= abs(_tp)

    # ---- 账户 ----
    username = str(profile.get("username") or "").strip() or "未获取（运行一次后显示）"
    magic_text = str(profile.get("magic_text") or "").strip()
    if not magic_text and profile.get("magic") is not None:
        try:
            magic_text = f"{float(profile['magic']):,.1f}"
        except (TypeError, ValueError):
            magic_text = "未获取"
    if not magic_text:
        magic_text = "未获取"
    sample_now = len(history)

    # ===== 卡片 1：总览看板 =====
    status_html = _status_banner(
        enabled=enabled,
        halted=halted,
        halt_reason=halt_reason,
        stop_loss_hit=stop_loss_hit,
        take_profit_hit=take_profit_hit,
        last_err=last_err,
        pending_total=pending_total,
        unresolved_total=unresolved_total,
        updated_short=upd_short,
    )
    overview_body = (
        status_html
        + f'<div style="{S_ROW};margin-top:14px">'
        + _kpi_account(username, magic_text)
        + _kpi_today(today)
        + _kpi_sample(sample_now, bootstrap_size)
        + "</div>"
    )
    card_overview = _card("总览", [_html(overview_body)])

    # ===== 卡片 2：本轮决策建议 & 遗漏热度 =====
    sug = last_result.get("suggestion") if isinstance(last_result, dict) else None
    sug = sug if isinstance(sug, dict) else {}
    notice = str(
        (last_result.get("notice") if isinstance(last_result, dict) else "")
        or last_error
        or "本轮还没有执行记录"
    )
    decision_body = _decision_banner(sug, notice) + _miss_panel(summary.get("stats") or {}, thresholds)
    card_decision = _card("本轮决策建议", [_html(decision_body)])

    # ===== 卡片 3：周期战绩矩阵 =====
    period_body = (
        f'<div style="{S_ROW}">'
        + "".join(_period_card(name, periods.get(key) or {}) for key, name in _PERIODS)
        + "</div>"
    )
    card_periods = _card("周期战绩", [_html(period_body)])

    # ===== 卡片 4：近期开奖走势 =====
    if history:
        recent_body = _recent_panel(history)
    else:
        recent_body = _empty_hint("暂无开奖记录。插件运行并采集到开奖后会在此展示三骰点阵与冷热走势。")
    card_recent = _card("近期开奖走势", [_html(recent_body)])

    # ===== 卡片 5：命中统计（表 1）=====
    stat_meta = (
        f"样本 {int(summary.get('sample_size') or 0)} 期 · "
        f"{str(summary.get('sample_hint') or '')} · 出手门槛 {int(min_sample or 0)} 期"
    )
    card_stat = _card(
        "命中统计",
        [_text(stat_meta), _html(_stat_table(summary, thresholds))],
    )

    # ===== 卡片 6：返还率与数学期望（表 2）=====
    card_rate = _card(
        "返还率与数学期望",
        [
            _text("决策依据：返还率 < 100% 即长期负期望，庄家优势恒为正。"),
            _html(_rate_table(summary)),
        ],
    )

    # ===== 卡片 7：风险声明 =====
    risk_body = _risk_card(
        str(summary.get("disclaimer") or ""),
        str(summary.get("ban_note") or ""),
    )
    card_risk = _card("理性提示与风险声明", [_html(risk_body)])

    return [
        card_overview,
        card_decision,
        card_periods,
        card_recent,
        card_stat,
        card_rate,
        card_risk,
    ]

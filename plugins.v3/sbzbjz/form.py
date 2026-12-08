"""配置表单构建。

把「宿主可渲染的 Vuetify 表单」与「插件运行时状态」解耦，集中在这一处生成：

- :func:`build_form` 产出 ``(form, default)``，供 :meth:`Sbzbjz.get_form` 直接返回；
- :func:`to_v3_form` 把内部字段定义转成 V3 宿主认的 ``component/props/content`` 结构。

契约（单元测试锁定，改动务必保持）：

- 返回 ``(form, default)``，``len(form) == 1``，``form[0]["component"] == "VForm"``；
- ``form[0]["content"]`` 每项是 ``VRow`` → ``VCol`` → 仅限
  ``VSwitch`` / ``VTextField`` / ``VSelect``；
- ``props.model`` 的集合必须与 ``default.keys()`` **完全一致**（全部键一个不多、一个不少）；
- 所有 ``VSelect`` 的 model 出现顺序严格为 ``["notify_scope", "site_name", "plays"]``。

因此**禁止**在字段列表里插入新的 ``select`` 类型字段，也禁止调整这三个
select 字段彼此的前后次序。
"""

from __future__ import annotations

from typing import Any, Dict, List

__all__ = ["build_form", "to_v3_form", "FIELD_GROUPS"]

#: 分组前缀：让用户在长表单里一眼定位配置区。
G_BASE = "基础 · "
G_SITE = "站点 · "
G_PARSE = "解析 · "
G_FETCH = "调度 · "
G_STRATEGY = "策略 · "
G_RISK = "风控 · "
G_SCHED = "调度 · "
G_COMPAT = "兼容 · "

#: 已废弃但仍保留（兼容旧配置）的字段后缀，明确告知当前生效逻辑。
_DEPRECATED = "〔已废弃·兼容保留〕"


def to_v3_form(fields: List[dict]) -> List[dict]:
    """把内部字段定义转换成 V3 宿主能渲染的 Vuetify JSON。

    V3 只认 ``component`` / ``props`` / ``content`` 结构，
    V2 的 ``id`` / ``title`` / ``type`` 会被整段忽略——配置页因此一片空白。
    ``props.model`` 就是 :meth:`_apply_config` 读取的 key，必须一一对应。
    """
    rows: List[dict] = []
    cols: List[dict] = []
    for field in fields:
        kind = field.get("type")
        props: Dict[str, Any] = {
            "model": field["id"],
            "label": field["title"],
        }
        if kind == "switch":
            component = "VSwitch"
        elif kind == "select":
            component = "VSelect"
            if not field.get("single"):
                props["multiple"] = True
                props["chips"] = True
            props["items"] = [
                {"title": opt["title"], "value": opt["value"]}
                for opt in field.get("options", [])
            ]
        else:
            component = "VTextField"
            if field.get("placeholder"):
                props["placeholder"] = field["placeholder"]
        if field.get("tooltip"):
            props["hint"] = field["tooltip"]
            props["persistentHint"] = True
        cols.append(
            {
                "component": "VCol",
                "props": {"cols": 12, "md": 6},
                "content": [{"component": component, "props": props}],
            }
        )
        if len(cols) == 2:
            rows.append({"component": "VRow", "content": cols})
            cols = []
    if cols:
        rows.append({"component": "VRow", "content": cols})
    return [{"component": "VForm", "content": rows}]


def _threshold_text(miss_threshold: Dict[str, Any], shunzi: str, baozi: str, default_map: Dict[str, Any]) -> str:
    try:
        return ",".join(
            f"{key}:{miss_threshold.get(key, default_map[key])}"
            for key in (shunzi, baozi)
        )
    except Exception:
        return f"{shunzi}:8,{baozi}:35"


def build_form(
    site_options: List[dict],
    values: Dict[str, Any],
    *,
    plays: List[str],
    forumids: List[int],
    miss_threshold: Dict[str, Any],
    shunzi: str,
    baozi: str,
    default_miss_threshold: Dict[str, Any],
    market_ban_note: str = "",
) -> tuple[List[dict], Dict[str, Any]]:
    """构建配置表单与默认值。

    Args:
        site_options: 站点下拉项 ``[{"title", "value"}, ...]``。
        values: 插件当前运行时/配置值（形如 ``self._xxx``），用于填默认值。
        plays: 当前参与的玩法列表。
        forumids: 板块 id 列表。
        miss_threshold: 当前遗漏阈值映射。
        shunzi / baozi: 顺子、豹子的玩法字符串（用于拼遗漏阈值的默认文本）。
        default_miss_threshold: 玩法 -> 默认遗漏阈值，用于缺省兜底。
        market_ban_note: 市场/负期望相关提示（``auto_bet`` 字段的 hint 会带上）。

    Returns:
        ``(form, default)``：可直接由 ``get_form`` 返回。
    """
    threshold_text = _threshold_text(miss_threshold, shunzi, baozi, default_miss_threshold)

    form: List[dict] = [
        # ---- 基础 ----
        {
            "id": "enabled",
            "title": G_BASE + "启用插件",
            "type": "switch",
            "default": values["enabled"],
            "tooltip": "总开关。关闭后不再定时抓取，也不推送任何消息",
        },
        {
            "id": "run_after_save",
            "title": G_BASE + "保存后运行一次",
            "type": "switch",
            "default": values["run_after_save"],
            "tooltip": "保存配置后立即在后台跑一轮，马上看到最新数据（样本未补齐时会自动补样本）",
        },
        {
            "id": "notify",
            "title": G_BASE + "发送通知",
            "type": "switch",
            "default": values["notify"],
            "tooltip": "通知总开关。关闭后中奖与出错也不再推送",
        },
        {
            "id": "notify_scope",
            "title": G_BASE + "通知范围",
            "type": "select",
            "single": True,
            "default": values["notify_scope"],
            "options": [
                {"title": "仅中奖与出错（推荐）", "value": values["_notify_scope_important"]},
                {"title": "每轮都推建议", "value": values["_notify_scope_all"]},
            ],
            "tooltip": "默认只在中奖、出错时各推一条；每轮建议不推，避免刷屏",
        },
        {
            "id": "mark_notice_read",
            "title": G_BASE + "回帖后标记已读",
            "type": "switch",
            "default": values["mark_notice_read"],
            "tooltip": "把已处理的帖子标为已读，减少重复扫到旧帖",
        },
        # ---- 兼容（已废弃）----
        {
            "id": "only_notify",
            "title": G_COMPAT + "只提示不下注 " + _DEPRECATED,
            "type": "switch",
            "default": values["only_notify"],
            "tooltip": "当前已改为「建议即下注」，本开关不再生效，仅保留以兼容旧配置",
        },
        {
            "id": "auto_bet",
            "title": G_COMPAT + "允许自动下注 " + _DEPRECATED,
            "type": "switch",
            "default": values["auto_bet"],
            "tooltip": f"当前已默认建议即下注，本开关不再生效，仅保留以兼容旧配置。{market_ban_note}",
        },
        {
            "id": "dry_run",
            "title": G_COMPAT + "演练模式 " + _DEPRECATED,
            "type": "switch",
            "default": values["dry_run"],
            "tooltip": "当前不再有空转演练，本开关不再生效，仅保留以兼容旧配置",
        },
        # ---- 站点 ----
        {
            "id": "site_name",
            "title": G_SITE + "站点（从站点管理选择）",
            "type": "select",
            "single": True,
            "default": values["site_name"],
            "options": site_options,
            "tooltip": "直接选站点管理里已登录的站点即可，Cookie 自动读取，无需手填域名",
        },
        {
            "id": "cookie",
            "title": G_SITE + "Cookie（可选 · 直接粘贴）",
            "type": "text",
            "default": values["cookie"],
            "tooltip": "从站点管理读不到 Cookie 时才用：把浏览器整段 Cookie 粘进来覆盖",
        },
        {
            "id": "base_url",
            "title": G_SITE + "站点地址（可选）",
            "type": "text",
            "default": values["base_url"],
            "placeholder": "留空自动按所选站点推导",
            "tooltip": "一般留空即可，会自动按所选站点推导；特殊域名才手填，不含结尾斜杠",
        },
        {
            "id": "forumids",
            "title": G_SITE + "板块 ID",
            "type": "text",
            "default": ",".join(str(i) for i in forumids),
            "placeholder": "71",
            "tooltip": "多个用英文逗号分隔",
        },
        # ---- 解析 ----
        {
            "id": "thread_pattern",
            "title": G_PARSE + "帖子链接正则",
            "type": "text",
            "default": values["thread_pattern"],
            "tooltip": "从列表页提取 tid；写错会回退默认值并记错误日志",
        },
        {
            "id": "dice_pattern",
            "title": G_PARSE + "骰子点数正则",
            "type": "text",
            "default": values["dice_pattern"],
            "tooltip": "必须能抓到三个 1-6 的点数，抓不到就报解析失败",
        },
        {
            "id": "settle_pattern",
            "title": G_PARSE + "结算结果正则",
            "type": "text",
            "default": values["settle_pattern"],
            "tooltip": "抓输赢原文，用于统计真实盈亏",
        },
        # ---- 调度 / 抓取节奏 ----
        {
            "id": "bootstrap_size",
            "title": G_FETCH + "首次样本量",
            "type": "number",
            "default": values["bootstrap_size"],
            "tooltip": "200-300。首次启动分批抓满这些历史开奖并落盘；之后每轮只追加新增开奖",
        },
        {
            "id": "max_pages",
            "title": G_FETCH + "列表页最多翻页",
            "type": "number",
            "default": values["max_pages"],
            "tooltip": "上限 4（每页约 40 秒，翻 4 页已够发现新增开奖，翻多了只拖慢轮次）",
        },
        {
            "id": "max_threads_per_round",
            "title": G_FETCH + "每轮最多抓详情页",
            "type": "number",
            "default": values["max_threads_per_round"],
            "tooltip": "上限 200。按 10-30 秒间隔算，20 条约需 3-10 分钟",
        },
        {
            "id": "max_requests_per_day",
            "title": G_FETCH + "每日请求上限",
            "type": "number",
            "default": values["max_requests_per_day"],
            "tooltip": "0 表示不限。达到上限当日停止",
        },
        {
            "id": "min_interval",
            "title": G_FETCH + "最小请求间隔（秒）",
            "type": "number",
            "default": values["min_interval"],
            "tooltip": "不得小于 3 秒",
        },
        {
            "id": "max_interval",
            "title": G_FETCH + "最大请求间隔（秒）",
            "type": "number",
            "default": values["max_interval"],
            "tooltip": "实际间隔在最小与最大之间随机，且规避整分秒",
        },
        {
            "id": "timeout",
            "title": G_FETCH + "请求超时（秒）",
            "type": "number",
            "default": values["timeout"],
            "tooltip": "不得小于 5 秒",
        },
        {
            "id": "failure_limit",
            "title": G_FETCH + "连续失败上限",
            "type": "number",
            "default": values["failure_limit"],
            "tooltip": "连续解析或网络失败达到该值即当日停止，避免瞎跑",
        },
        # ---- 策略 ----
        {
            "id": "window",
            "title": G_STRATEGY + "统计窗口（期）",
            "type": "number",
            "default": values["window"],
            "tooltip": "只统计最近 N 期，不得小于 20",
        },
        {
            "id": "min_sample",
            "title": G_STRATEGY + "出手最小样本（期）",
            "type": "number",
            "default": values["min_sample"],
            "tooltip": "窗口内样本不足此值一律不出手，避免薄样本当信号；不得小于 20",
        },
        {
            "id": "plays",
            "title": G_STRATEGY + "参与玩法",
            "type": "select",
            "default": list(plays),
            "options": [
                {"title": "顺子", "value": shunzi},
                {"title": "豹子", "value": baozi},
            ],
            "multiple": True,
            "tooltip": "两种玩法都是负期望，豹子返还率略高",
        },
        {
            "id": "miss_threshold",
            "title": G_STRATEGY + "遗漏阈值",
            "type": "text",
            "default": threshold_text,
            "placeholder": "顺子:8,豹子:35",
            "tooltip": "连续遗漏达到阈值才出手；留空按平均等待期推导（顺子 8、豹子 35）。格式 玩法:期数，逗号分隔",
        },
        {
            "id": "min_bet",
            "title": G_STRATEGY + "单注下限",
            "type": "number",
            "default": values["min_bet"],
            "tooltip": "单位与站点一致",
        },
        {
            "id": "max_bet",
            "title": G_STRATEGY + "单注上限",
            "type": "number",
            "default": values["max_bet"],
            "tooltip": "小于下限时自动交换",
        },
        # ---- 风控（0 = 不限）----
        {
            "id": "max_bets_per_day",
            "title": G_RISK + "每日最多下注次数",
            "type": "number",
            "default": values["max_bets_per_day"],
            "tooltip": "0 表示不限",
        },
        {
            "id": "max_stake_per_day",
            "title": G_RISK + "每日投入上限",
            "type": "number",
            "default": values["max_stake_per_day"],
            "tooltip": "0 表示不限",
        },
        {
            "id": "stop_loss",
            "title": G_RISK + "止损（当日亏损）",
            "type": "number",
            "default": values["stop_loss"],
            "tooltip": "0 表示不启用。触发后当日停止，次日恢复",
        },
        {
            "id": "take_profit",
            "title": G_RISK + "止盈（当日盈利）",
            "type": "number",
            "default": values["take_profit"],
            "tooltip": "0 表示不启用。触发后当日停止，次日恢复",
        },
        # ---- 调度 ----
        {
            "id": "poll_minutes",
            "title": G_SCHED + "轮询间隔（分钟）",
            "type": "number",
            "default": values["poll_minutes"],
            "tooltip": "每 N 分钟唤醒一次；只在下方开奖窗口内真正请求站点",
        },
        {
            "id": "draw_window",
            "title": G_SCHED + "开奖窗口（±分钟）",
            "type": "number",
            "default": values["draw_window"],
            "tooltip": "围绕整点与半点前后各 N 分钟抓取。默认 ±12 覆盖实测开奖时间",
        },
        {
            "id": "cron",
            "title": G_SCHED + "自定义 cron（高级）",
            "type": "text",
            "default": values["cron"],
            "placeholder": "留空 = 使用上面的窗口调度",
            "tooltip": "留空即用窗口调度；填写后完全按此 5 段表达式执行，忽略上面两项",
        },
    ]

    default: Dict[str, Any] = {
        "enabled": values["enabled"],
        "notify": values["notify"],
        "notify_scope": values["notify_scope"],
        "only_notify": values["only_notify"],
        "auto_bet": values["auto_bet"],
        "dry_run": values["dry_run"],
        "mark_notice_read": values["mark_notice_read"],
        "run_after_save": values["run_after_save"],
        "site_name": values["site_name"],
        "cookie": values["cookie"],
        "base_url": values["base_url"],
        "forumids": ",".join(str(i) for i in forumids),
        "thread_pattern": values["thread_pattern"],
        "dice_pattern": values["dice_pattern"],
        "settle_pattern": values["settle_pattern"],
        "bootstrap_size": values["bootstrap_size"],
        "max_pages": values["max_pages"],
        "max_threads_per_round": values["max_threads_per_round"],
        "max_requests_per_day": values["max_requests_per_day"],
        "min_interval": values["min_interval"],
        "max_interval": values["max_interval"],
        "timeout": values["timeout"],
        "failure_limit": values["failure_limit"],
        "window": values["window"],
        "min_sample": values["min_sample"],
        "plays": list(plays),
        "miss_threshold": threshold_text,
        "min_bet": values["min_bet"],
        "max_bet": values["max_bet"],
        "max_bets_per_day": values["max_bets_per_day"],
        "max_stake_per_day": values["max_stake_per_day"],
        "stop_loss": values["stop_loss"],
        "take_profit": values["take_profit"],
        "poll_minutes": values["poll_minutes"],
        "draw_window": values["draw_window"],
        "cron": values["cron"],
    }
    return to_v3_form(form), default

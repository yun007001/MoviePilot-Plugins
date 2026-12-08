"""逮顺捉豹 —— MoviePilot V3 插件。

站点：Sky（``hdsky.me``）骰子板块。本插件做三件事：

1. **读**：抓列表页发现新帖，抓详情页取三颗骰子的点数与结算结果。
2. **算**：把历史点数落盘，统计顺子 / 豹子的理论概率、实际频率、
   当前遗漏与最大遗漏，并给出**期望收益为负**的量化提示。
3. **执行**：只要策略给出「建议」，就回帖下注；读不到站点 Cookie 时才退化为只提示。

设计红线
--------
* **不猜**。站点 DOM 没有任何样本可依，因此所有解析规则都是可配置
  正则；匹配不上就抛 :class:`parsers.ParseError`，页面上写"解析失败"
  并附原始片段，绝不返回看起来像样的假值。
* **不赌**。骰子赔率对玩家是负期望（顺子返还率 86.67%、豹子 91.67%），
  插件把这件事写在页面首屏与每条通知里，而不是包装成"稳赚策略"。
* **零副作用导入**。模块导入期不建连接、不起任务、不读文件。
* **零第三方依赖**。只用标准库与宿主自带依赖。

宿主耦合点全部做了防御性导入：任何一处 API 在不同版本上缺失，插件
仍然能加载，只是对应能力降级并记录警告，而不是整个插件炸掉。
"""

from __future__ import annotations

import html
import importlib
import inspect
import random
import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import dice, form, parsers, strategy, ui
from .client import (
    AuthError,
    NetworkError,
    QuotaExceeded,
    ResponseError,
    SkyClient,
    compose_form_hint,
    find_formhash,
    formhash_hint,
    is_thread_unavailable,
    mask,
    page_probe_hint,
    reply_result,
)
from .store import (
    ST_FAILED,
    ST_PARSED,
    ST_SEEN,
    ST_SETTLED,
    ST_SUBMITTED,
    Store,
)

__version__ = "0.2.44"

# --------------------------------------------------------------------------
# 宿主 API 防御性导入
#
# V3 的插件基类与事件系统是硬依赖：缺了它们插件根本没法被识别，所以
# 这两个用最直白的方式导入。其余（事件注册、定时任务、站点 Cookie）都
# 可能因版本差异而缺失，一律降级。
# --------------------------------------------------------------------------

from app.plugins import _PluginBase  # noqa: E402

try:  # 事件总线：缺了就不能注册命令，但插件本体照常工作
    from app.sdk.events import eventmanager

    _HAS_EVENTS = True
except Exception:  # pragma: no cover - 仅在某些宿主版本触发
    eventmanager = None  # type: ignore[assignment]
    _HAS_EVENTS = False

try:
    # V3 把 EventType 放在 app.schemas.types；部分旧版放在 app.sdk.events。
    from app.schemas.types import EventType  # type: ignore
except Exception:  # pragma: no cover
    try:
        from app.sdk.events import EventType  # type: ignore
    except Exception:
        EventType = None  # type: ignore[assignment]

if eventmanager is None or EventType is None:
    _HAS_EVENTS = False

try:  # 定时任务触发器
    from apscheduler.triggers.cron import CronTrigger

    _HAS_CRON = True
except Exception:  # pragma: no cover
    CronTrigger = None  # type: ignore[assignment]
    _HAS_CRON = False

def _import_site_backend(path: str, attr: str) -> Any:
    """按 (模块路径, 属性名) 取站点后端类，取不到返回 ``None``。

    宿主的站点辅助模块几经搬迁：v3 在 ``app.sdk.network`` 暴露
    ``SitesHelper``，v2.5+ 在 ``app.sdk.sites`` 暴露 ``SiteHelper``，
    更早的在 ``app.sdk.site``；都没有时退到数据库层
    ``app.db.oper.site.SiteOper``。逐个试，不猜也不硬依赖。
    """
    try:
        module = importlib.import_module(path)
    except Exception:  # pragma: no cover - 取决于宿主版本
        return None
    return getattr(module, attr, None)


#: 站点后端候选类，按优先级排列；实例化失败的后端会被跳过。
_SITE_BACKENDS: List[Any] = [
    backend
    for backend in (
        _import_site_backend("app.sdk.network", "SitesHelper"),
        _import_site_backend("app.sdk.sites", "SiteHelper"),
        _import_site_backend("app.sdk.site", "SiteHelper"),
        _import_site_backend("app.db.oper.site", "SiteOper"),
    )
    if backend is not None
]

_CN_TZ = timezone(timedelta(hours=8))

#: 连续解析失败达到此值即停止当日抓取。宁可停，也不要继续猜。
DEFAULT_FAILURE_LIMIT = 5

#: 单轮最多在详情页上花多少次请求。列表页只取 tid 很便宜，详情页贵。
DEFAULT_MAX_THREADS_PER_ROUND = 20

#: 单日请求上限默认值。20 秒一次、一天 12 小时也就两千出头。
DEFAULT_MAX_REQUESTS_PER_DAY = 1200

#: 开奖并非严格落在整点/半点，而是在其前后十几分钟内浮动
#: （实测 08:32 / 16:51 / 17:24 / 18:40 / 02:33 / 06:52）。
#: 因此调度用「每 N 分钟唤醒 + 只在上两个时刻附近真正抓取」，
#: 取代原先写死的 ``*/30 * * * *``——后者会在 08:30 去抓 08:32 才开的奖。
DEFAULT_POLL_MINUTES = 5
DEFAULT_DRAW_WINDOW = 10
#: 老版本默认窗口（±12）。与 LEGACY_CRON 同理：值等于旧默认即视为「未自定义」，
#: 升级后自动迁移到新的 ±10，避免存量配置被旧默认值卡住、改了默认却不生效。
LEGACY_DRAW_WINDOW = 12
#: 老版本存下来的默认值，视作「未自定义」，自动迁移到窗口调度。
LEGACY_CRON = "*/30 * * * *"
#: 整点/半点两个锚点，窗口围绕它们展开。
DRAW_MARKS = (0, 30)

#: 首次启动要落盘的历史样本量。抓满后后续轮次只追加新增开奖，
#: 不再重复扫历史帖；按单轮 20 条算，分批跨轮补齐，不会一轮卡住。
DEFAULT_BOOTSTRAP_SIZE = 250
MIN_BOOTSTRAP_SIZE = 200
MAX_BOOTSTRAP_SIZE = 300

#: 通知范围。默认 ``important``：只在「中奖」和「出错」时推一条，
#: 每轮的建议/跳过一律不推——建议每半小时刷一次，只会被当噪音划走。
NOTIFY_SCOPE_IMPORTANT = "important"
#: 兼容旧行为：每轮都推建议。
NOTIFY_SCOPE_ALL = "all"
#: 同一句错误文案在多少秒内不重复推送。一轮接一轮的同类失败（例如站点
#: 502、Cookie 失效）只该提醒一次，而不是每 5 分钟响一次。
ERROR_NOTICE_INTERVAL = 1800

#: 帖子页拿不到 formhash 时，依次去这些页面兜底。
#: NexusPHP 的 formhash 由**用户 secret** 算出，同一会话在任何已登录页面上
#: 都是同一个值，所以帖子页没有表单（未开奖帖、主题把回复区换成 AJAX 面板）
#: 时，去首页/控制面板捞一个同样能用。这条兜底是 2026-12-05 那批
#: 「找不到 formhash，跳过下注」日志的直接对策。
FORMHASH_FALLBACK_PATHS = ("index.php", "usercp.php")

#: 结算时最多额外翻几页往回找自己的楼层。
#: 每页 10 楼，下注后一般不会再有太多新楼层，2 页足够覆盖；
#: 上限存在的意义是别为了让一笔结算把请求配额烧光。
SETTLE_MAX_EXTRA_PAGES = 3

#: 一轮最多补结算几笔。刚上线时可能积压十几笔待结算，
#: 一次全补会瞬间发出几十个请求，触发站点配额或风控；
#: 分两三轮补完更稳，也不影响正确性（帖子开奖后不会变）。
SETTLE_MAX_PER_ROUND = 6

#: 结算抓取的超时/重试（比主流程更短更克制）。
#: 主流程单请求 20 秒 × 最多 5 次重试，一个卡死的老帖能耗掉 ~130 秒并拖垮整轮；
#: 结算只需要「能抓到就抓、抓不到就下一轮」，用短超时+少重试即可，抓不到
#: 也不会污染「连续失败」停盘计数。
SETTLE_FETCH_TIMEOUT = 12.0
SETTLE_FETCH_RETRY = 1

#: 同一笔下注最多补结算多少次；超过就放弃（配合 store.record_settle_attempt
#: 的账龄判据：隔了十几小时还结算不了的老注会被直接放弃，让位给新注）。
SETTLE_GIVE_UP_AFTER = 20


def _now() -> datetime:
    return datetime.now(_CN_TZ)


def _fmt_dt(value: Any) -> str:
    if not value:
        return "-"
    return str(value)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y", "t"):
        return True
    if text in ("0", "false", "no", "off", "n", "f", ""):
        return False
    return default


def _as_int(value: Any, default: int = 0, *, minimum: Optional[int] = None) -> int:
    try:
        text = str(value).strip()
        try:
            result = int(text)
        except ValueError:
            # 兼容 "10.0" / "1e3" 这类数字型表单可能传来的浮点字符串
            result = int(float(text))
    except (TypeError, ValueError):
        result = default
    if minimum is not None and result < minimum:
        result = minimum
    return result


def _as_float(value: Any, default: float = 0.0, *, minimum: Optional[float] = None) -> float:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        result = default
    if minimum is not None and result < minimum:
        result = minimum
    return result


def _split_ints(value: Any) -> List[int]:
    """把 "71,72,73" 或 [71, 72] 解析成正整数列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = str(value).replace("，", ",").replace(" ", ",").split(",")
    out: List[int] = []
    for item in items:
        try:
            num = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if num > 0 and num not in out:
            out.append(num)
    return out


def _draw_minutes(poll: int, window: int) -> List[int]:
    """生成本小时内的抓取分钟列表（0-59，升序、去重）。

    用**全局分钟网格** ``0, poll, 2*poll, ...`` 再按窗口过滤，而不是围绕
    每个锚点各自展开——后者会产生相位断档（poll=5/window=12 时 43 分
    丢失，18:40 的开奖要等到 18:48 才抓）。网格保证任意窗口内的开奖
    最多等 ``poll`` 分钟就有一轮抓取。

    ``window`` 最大 15：15 时两个窗口相接，等价于全天轮询。
    """
    step = max(1, int(poll or DEFAULT_POLL_MINUTES))
    span = max(0, min(15, int(window or 0)))
    if span == 0:
        return sorted({mark % 60 for mark in DRAW_MARKS if mark % step == 0})
    return [
        minute
        for minute in range(0, 60, step)
        if any(min((minute - mark) % 60, (mark - minute) % 60) <= span
               for mark in DRAW_MARKS)
    ]


def _in_draw_window(moment: Optional[datetime] = None, *,
                    window: int = DEFAULT_DRAW_WINDOW) -> bool:
    """当前时刻到最近整点/半点的环形距离是否在窗口内。

    cron 回调里的第二道闸门：trigger 只按分钟表唤醒，这里判的是**连续窗口**，
    所以宿主调度即便有几十秒漂移、或用户自定义 cron 到了窗口内的任意分钟，
    都不会误杀，也不会在空档期白白请求站点。
    """
    now = moment or _now()
    span = max(0, min(15, int(window or 0)))
    minute = now.minute % 60
    return any(
        min((minute - mark) % 60, (mark - minute) % 60) <= span
        for mark in DRAW_MARKS
    )


try:
    # 已核对 app/sdk/logging.py 全文：__all__ 只有 ["logger"]，没有 get_logger 工厂。
    # 取不到就退化成静默，日志缺失不该让插件加载失败。
    from app.sdk.logging import logger as _module_logger
except Exception:  # pragma: no cover - 仅防御
    _module_logger = None


class _LoggerAdapter:
    """把 ``SkyClient`` 需要的 ``logger.info/warning/...`` 桥接到主类的 ``_log``。

    ``SkyClient`` 的构造参数要求一个带 ``debug/info/warning/error`` 四方法的对象，
    而主类只有 ``_log(level, message)`` 这一个统一入口。这里做一层最小适配，
    顺手把消息里的敏感串过一遍 ``client.mask``，避免 Cookie 顺着异常日志漏出去。
    """

    __slots__ = ("_sink",)

    def __init__(self, sink: Callable[[str, str], None]) -> None:
        self._sink = sink

    def _emit(self, level: str, message: Any) -> None:
        try:
            self._sink(level, mask(str(message)))
        except Exception:  # 日志绝不能反噬业务
            pass

    def debug(self, message: Any) -> None:
        self._emit("debug", message)

    def info(self, message: Any) -> None:
        self._emit("info", message)

    def warning(self, message: Any) -> None:
        self._emit("warning", message)

    def error(self, message: Any) -> None:
        self._emit("error", message)


def _register_action(func):
    """条件注册插件动作事件。

    宿主的事件总线用 ``handler.__qualname__`` 定位插件类与方法，
    所以被装饰的必须是**类里的实名方法**，不能是闭包或 lambda：
    这里只做转发并原样返回函数，保留原来的 qualname。

    宿主没有事件总线时原样返回，命令功能降级为不可用但不影响主流程。
    """
    if not _HAS_EVENTS:
        return func
    try:
        return eventmanager.register(EventType.PluginAction)(func)
    except Exception:
        # 注册失败不能让整个插件导入失败
        return func


# --------------------------------------------------------------------------
# 宿主站点管理访问层
#
# 宿主的站点辅助模块在版本之间搬过至少三次家（见 `_SITE_BACKENDS`），
# 这里统一收口成两种能力：列出站点、按名字 / 域名取站点。
#
# 注意：所有后端都要**先实例化再调方法**。早先的实现把实例方法当类方法调
# （`_SiteHelper.get_sites()`），少了 self 直接抛 TypeError 又被 except 吞掉，
# 外部表现就是「站点下拉永远是空的、域名也推不出来」。


def _site_sources() -> List[Any]:
    """按优先级返回可用的站点后端实例；构造失败的后端直接跳过。"""
    sources: List[Any] = []
    for backend in _SITE_BACKENDS:
        try:
            instance = backend() if isinstance(backend, type) else backend
        except Exception:  # pragma: no cover - 取决于宿主环境
            continue
        if instance is not None:
            sources.append(instance)
    return sources


def _site_attr(item: Any, *names: str) -> str:
    """从 dict / ORM 对象 / 带方法对象里取第一个非空值，统一转字符串。"""
    for name in names:
        if isinstance(item, dict):
            value = item.get(name)
        else:
            value = getattr(item, name, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                value = None
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _site_record(item: Any) -> Optional[dict]:
    """把一个后端的站点对象归一化成 ``{"name","domain","cookie"}``。"""
    if item is None:
        return None
    name = _site_attr(item, "name", "site_name", "id")
    domain = _site_attr(item, "domain", "url", "base_url", "site_url")
    if not name and not domain:
        return None
    if domain and not domain.startswith("http"):
        domain = "https://" + domain.lstrip("/")
    return {
        "name": name,
        "domain": domain.rstrip("/"),
        "cookie": _site_attr(item, "cookie", "get_cookie", "cookies"),
    }


def _list_site_records() -> List[dict]:
    """遍历所有后端取站点列表，按名字去重；第一个有结果的后端即返回。"""
    for source in _site_sources():
        for method_name in ("get_sites", "list"):
            method = getattr(source, method_name, None)
            if not callable(method) or inspect.iscoroutinefunction(method):
                continue
            try:
                items = method()
            except Exception:
                continue
            if inspect.isawaitable(items):
                closer = getattr(items, "close", None)
                if callable(closer):
                    closer()
                continue
            records: List[dict] = []
            seen: set[str] = set()
            for item in items or []:
                record = _site_record(item)
                if not record:
                    continue
                key = (record["name"] or record["domain"]).lower()
                if key in seen:
                    continue
                seen.add(key)
                records.append(record)
            if records:
                return records
    return []


def _find_site_record(name: str = "", domain: str = "") -> Optional[dict]:
    """按站点名（优先）或域名找一条站点记录，找不到返回 ``None``。"""
    name_key = (name or "").strip().lower()
    domain_key = (domain or "").strip().lower().replace("https://", "").replace("http://", "")
    records = _list_site_records()
    if name_key:
        for record in records:
            if record["name"].lower() == name_key:
                return record
    if domain_key:
        for record in records:
            record_domain = record["domain"].lower()
            if domain_key in record_domain or record_domain.replace("https://", "") == domain_key:
                return record
    # 有的后端只提供按域名取 indexer 的接口（v3 的 SitesHelper 就是）
    for source in _site_sources():
        for method_name, argument in (("get_indexer", domain or name), ("get_site", name)):
            if not argument:
                continue
            method = getattr(source, method_name, None)
            if not callable(method) or inspect.iscoroutinefunction(method):
                continue
            try:
                record = _site_record(method(argument))
            except Exception:
                continue
            if record:
                return record
    return None


class Sbzbjz(_PluginBase):
    """逮顺捉豹主类。类名必须与插件 ID 的大小写形式完全一致。"""

    # ---- 插件元信息（宿主从这些类属性读，不要改成实例属性） ----
    plugin_name = "逮顺捉豹"
    plugin_desc = (
        "统计 Sky 骰子板块的顺子 / 豹子走势并推送下注建议。"
        "默认只提示不下注；骰子赔率为负期望，请理性看待。"
    )
    plugin_icon = "https://raw.githubusercontent.com/yun007001/MoviePilot-Plugins/main/icons/sbzbjz.png"
    plugin_version = __version__
    plugin_author = "sbzbjz"
    author_url = "https://github.com/yun007001"
    plugin_config_prefix = "sbzbjz_"
    plugin_order = 60
    auth_level = 1

    def __init__(self) -> None:
        """只赋默认值。导入期零副作用：不建目录、不连网、不起线程。"""
        super().__init__()

        # ---- 开关类 ----
        self._enabled = False
        self._notify = True
        #: 通知范围：``important``＝只在中奖/出错时推（默认）；``all``＝每轮都推建议
        self._notify_scope = NOTIFY_SCOPE_IMPORTANT
        #: (最近一次出错文案, 推送时刻)，同一句话在 ERROR_NOTICE_INTERVAL 内不重复推
        self._error_notice_state: Tuple[str, float] = ("", 0.0)
        self._only_notify = False
        self._auto_bet = True
        self._dry_run = False
        self._mark_notice_read = False
        self._run_after_save = True

        # ---- 站点 / 抓取 ----
        self._site_name = "hdsky"
        self._base_url = "https://hdsky.me"
        #: 可选：用户直接粘贴的 Cookie。非空时优先于站点管理读取（保存在插件配置里）。
        self._cookie = ""
        self._forumids: List[int] = [71]
        self._thread_pattern = parsers.DEFAULT_THREAD_PATTERN
        self._dice_pattern = parsers.DEFAULT_DICE_PATTERN
        self._settle_pattern = parsers.DEFAULT_SETTLE_PATTERN
        self._max_pages = 4
        self._bootstrap_size = DEFAULT_BOOTSTRAP_SIZE
        self._max_threads_per_round = DEFAULT_MAX_THREADS_PER_ROUND
        self._max_requests_per_day = DEFAULT_MAX_REQUESTS_PER_DAY
        self._min_interval = 10.0
        self._max_interval = 30.0
        self._timeout = 20.0
        self._failure_limit = DEFAULT_FAILURE_LIMIT

        # ---- 策略参数 ----
        self._window = strategy.DEFAULT_WINDOW
        self._min_sample = strategy.DEFAULT_MIN_SAMPLE
        self._min_bet = strategy.DEFAULT_MIN_BET
        self._max_bet = strategy.DEFAULT_MAX_BET
        self._miss_threshold: Dict[str, int] = dict(strategy.DEFAULT_MISS_THRESHOLD)
        self._plays: List[str] = [dice.SHUNZI, dice.BAOZI]

        # ---- 风控 ----
        self._max_bets_per_day = 0
        self._max_stake_per_day = 0
        self._stop_loss = 0
        self._take_profit = 0

        # ---- 调度 ----
        self._poll_minutes = DEFAULT_POLL_MINUTES
        self._draw_window = DEFAULT_DRAW_WINDOW
        # 非空时完全按用户自定义 cron 执行；空则用上面的窗口调度。
        self._cron = ""

        # ---- 运行时对象（init_plugin 里建，stop_service 里释放） ----
        self._store: Optional[Store] = None
        self._client: Optional[SkyClient] = None
        self._lock = threading.RLock()
        self._running = False
        self._stop_event = threading.Event()
        self._bootstrap_thread: Optional[threading.Thread] = None
        # 开奖窗口内定时轮次撞上长轮次（多为 bootstrap）时登记补跑，
        # 当前轮一结束就立刻补一轮，绝不把开奖窗口内的采集请求丢掉。
        self._catchup_pending = False
        self._catchup_thread: Optional[threading.Thread] = None
        self._last_result: Dict[str, Any] = {}
        self._last_error = ""
        # 线程内临时缓存的 formhash：只存内存，stop_service 时清空
        self._formhash_cache: Dict[int, str] = {}
        # 页面探针：同一类页面每个进程只打一次。把「抓回来的页面到底有什么
        # 表单/输入框/令牌字段」写进日志，站点改模板时不必再从零猜（零额外请求）。
        self._probed: set[str] = set()
        # compose 表单（浏览器真正提交的那一张）只打一次，避免刷屏
        self._probed_compose: bool = False
        # 站点整站都不渲染 formhash 时置 True，之后直接用空令牌下注，
        # 省掉每注 3-4 次白跑的请求（那 80 秒延迟会让帖子先被自动锁定）
        self._formhash_absent: bool = False
        # 样本补齐时缓存的待解析 (tid, forumid) 队列：翻页发现一次，跨轮次慢慢啃，
        # 避免每轮都重翻 20 页列表被限速拖到“一辈子凑不齐 250 条”。
        # 存成 (tid, forumid) 元组，抓详情时按帖子**真实所属板块**传参，
        # 多板块配置下不会再把所有帖子都当成第 0 个板块去抓。
        self._tids_backlog: List[Tuple[int, int]] = []

    # ======================================================================
    # 生命周期
    # ======================================================================

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """可重复调用。先无条件停一次，保证不会出现两个实例在跑。"""
        self.stop_service()

        if config:
            self._apply_config(config)

        if not self._enabled:
            self._log("info", "插件未启用，不初始化运行时资源")
            return

        try:
            data_path = self.get_data_path()
        except Exception as exc:  # 宿主 API 差异兜底
            self._log("error", f"取数据目录失败：{exc}")
            self._last_error = f"取数据目录失败：{exc}"
            return

        try:
            self._store = Store(data_path)
            self._store.load()
        except Exception as exc:
            self._log("error", f"状态文件加载失败：{exc}")
            self._last_error = f"状态文件加载失败：{exc}"
            self._store = None
            return

        self._client = SkyClient(
            base_url=self._base_url,
            cookie_provider=self._cookie_provider,
            timeout=self._timeout,
            min_interval=self._min_interval,
            max_interval=self._max_interval,
            daily_limit=self._max_requests_per_day,
            on_request=self._on_request,
            logger=_LoggerAdapter(self._log),
        )

        self._stop_event.clear()
        self._log(
            "info",
            f"初始化完成：板块 {self._forumids or '未配置'}，"
            f"参与 {'开启' if self._auto_bet else '关闭'}，"
            f"演练模式 {'是' if self._dry_run else '否'}",
        )
        # 启动后立刻在后台分批补样本；抓满后自动退出，后续轮次只做增量
        started_bootstrap = self._start_bootstrap_if_needed()
        # 「保存后运行一次」：样本已补齐（或已有样本）时立刻跑一轮，让用户点保存后
        # 马上看到最新数据；仍在补样本的场景由 bootstrap 线程负责，避免重复起轮次。
        if self._run_after_save and not started_bootstrap:
            self._kick_run("save")

    def stop_service(self) -> None:
        """可重复安全。只置标志与断开引用，不抛异常。"""
        try:
            self._running = False
            self._stop_event.set()
        except Exception:
            pass
        try:
            if self._store is not None:
                self._store.save()
        except Exception as exc:  # 落盘失败不该阻断卸载
            try:
                self._log("warning", f"停止时落盘失败：{exc}")
            except Exception:
                pass
        with self._lock:
            self._client = None
            self._store = None
            self._bootstrap_thread = None
            self._catchup_pending = False
            self._catchup_thread = None
            self._tids_backlog = []
        try:
            self._formhash_cache.clear()
            self._probed.clear()
            self._probed_compose = False
            self._formhash_absent = False
        except Exception:
            pass

    # ======================================================================
    # 配置
    # ======================================================================

    def _apply_config(self, config: dict) -> None:
        """把宿主播进来的扁平配置映射到实例字段。所有值都做类型兜底。"""
        cfg = config or {}

        self._enabled = _as_bool(cfg.get("enabled"), False)
        self._notify = _as_bool(cfg.get("notify"), True)
        scope = str(cfg.get("notify_scope") or NOTIFY_SCOPE_IMPORTANT).strip().lower()
        # 旧配置里没有这个键 → 落到 important（只在重要事件推），不会突然刷屏
        self._notify_scope = scope if scope in (NOTIFY_SCOPE_IMPORTANT, NOTIFY_SCOPE_ALL) else NOTIFY_SCOPE_IMPORTANT
        self._only_notify = _as_bool(cfg.get("only_notify"), False)
        self._auto_bet = _as_bool(cfg.get("auto_bet"), True)
        self._dry_run = _as_bool(cfg.get("dry_run"), False)
        self._mark_notice_read = _as_bool(cfg.get("mark_notice_read"), False)
        self._run_after_save = _as_bool(cfg.get("run_after_save"), True)

        self._site_name = str(cfg.get("site_name") or "hdsky").strip() or "hdsky"
        # 直接粘贴的 Cookie（可选）。空则继续走站点管理读取。
        self._cookie = str(cfg.get("cookie") or "").strip()
        base_url = str(cfg.get("base_url") or "").strip()
        if not base_url:
            # 留空：优先按所选站点自动推导域名，推不出再退回默认站。
            base_url = self._derive_base_url(self._site_name) or "https://hdsky.me"
        self._base_url = base_url.rstrip("/") or "https://hdsky.me"

        forumids = _split_ints(cfg.get("forumids"))
        self._forumids = forumids or [71]

        self._thread_pattern = str(cfg.get("thread_pattern") or "").strip() or parsers.DEFAULT_THREAD_PATTERN
        self._dice_pattern = str(cfg.get("dice_pattern") or "").strip() or parsers.DEFAULT_DICE_PATTERN
        self._settle_pattern = str(cfg.get("settle_pattern") or "").strip() or parsers.DEFAULT_SETTLE_PATTERN

        # 正则先编译一遍，写错了当场报出来，不要等到抓取时才炸
        for label, pattern in (
            ("帖子正则", self._thread_pattern),
            ("骰子正则", self._dice_pattern),
            ("结算正则", self._settle_pattern),
        ):
            try:
                parsers.compile_pattern(pattern)
            except ValueError as exc:
                self._log("error", f"{label}无效，已回退默认值：{exc}")
                if label == "帖子正则":
                    self._thread_pattern = parsers.DEFAULT_THREAD_PATTERN
                elif label == "骰子正则":
                    self._dice_pattern = parsers.DEFAULT_DICE_PATTERN
                else:
                    self._settle_pattern = parsers.DEFAULT_SETTLE_PATTERN

        # 列表页最多翻页：硬上限 4。真机实测每页约 40 秒（限速），翻 10 页光列表就
        # 要 7 分钟，一轮 11 分钟，开奖数据滞后一小时。只翻最新 4 页足够发现新增开奖。
        self._max_pages = _as_int(cfg.get("max_pages"), 4, minimum=1)
        self._max_pages = min(self._max_pages, 4)
        # 样本量限制在 200-300，防止用户填 3000 把当日配额一次烧光
        self._bootstrap_size = _as_int(
            cfg.get("bootstrap_size"), DEFAULT_BOOTSTRAP_SIZE, minimum=MIN_BOOTSTRAP_SIZE
        )
        self._bootstrap_size = min(self._bootstrap_size, MAX_BOOTSTRAP_SIZE)
        self._max_threads_per_round = _as_int(
            cfg.get("max_threads_per_round"), DEFAULT_MAX_THREADS_PER_ROUND, minimum=1
        )
        self._max_threads_per_round = min(self._max_threads_per_round, 200)
        self._max_requests_per_day = _as_int(
            cfg.get("max_requests_per_day"), DEFAULT_MAX_REQUESTS_PER_DAY, minimum=0
        )
        self._min_interval = _as_float(cfg.get("min_interval"), 10.0, minimum=3.0)
        self._max_interval = _as_float(cfg.get("max_interval"), 30.0, minimum=3.0)
        if self._max_interval < self._min_interval:
            self._min_interval, self._max_interval = self._max_interval, self._min_interval
        self._timeout = _as_float(cfg.get("timeout"), 20.0, minimum=5.0)
        self._failure_limit = _as_int(cfg.get("failure_limit"), DEFAULT_FAILURE_LIMIT, minimum=1)

        self._window = _as_int(cfg.get("window"), strategy.DEFAULT_WINDOW, minimum=20)
        self._min_sample = _as_int(
            cfg.get("min_sample"), strategy.DEFAULT_MIN_SAMPLE, minimum=20
        )
        self._min_bet = _as_int(cfg.get("min_bet"), strategy.DEFAULT_MIN_BET, minimum=1)
        self._max_bet = _as_int(cfg.get("max_bet"), strategy.DEFAULT_MAX_BET, minimum=1)
        if self._max_bet < self._min_bet:
            self._min_bet, self._max_bet = self._max_bet, self._min_bet

        threshold = cfg.get("miss_threshold")
        if isinstance(threshold, str) and threshold.strip():
            parsed: Dict[str, int] = {}
            for part in threshold.replace("，", ",").split(","):
                if ":" not in part and "=" not in part:
                    continue
                key, _, raw = part.replace("=", ":").partition(":")
                key = key.strip()
                if key in (dice.SHUNZI, dice.BAOZI):
                    parsed[key] = _as_int(raw, strategy.DEFAULT_MISS_THRESHOLD[key], minimum=1)
            if parsed:
                self._miss_threshold = {**strategy.DEFAULT_MISS_THRESHOLD, **parsed}
        elif isinstance(threshold, dict):
            merged = dict(strategy.DEFAULT_MISS_THRESHOLD)
            for key in (dice.SHUNZI, dice.BAOZI):
                if key in threshold:
                    merged[key] = _as_int(threshold[key], merged[key], minimum=1)
            self._miss_threshold = merged

        plays = cfg.get("plays")
        if isinstance(plays, (list, tuple)):
            picked = [p for p in plays if p in (dice.SHUNZI, dice.BAOZI)]
            self._plays = picked or [dice.SHUNZI, dice.BAOZI]

        self._max_bets_per_day = _as_int(cfg.get("max_bets_per_day"), 0, minimum=0)
        self._max_stake_per_day = _as_int(cfg.get("max_stake_per_day"), 0, minimum=0)
        self._stop_loss = _as_int(cfg.get("stop_loss"), 0, minimum=0)
        self._take_profit = _as_int(cfg.get("take_profit"), 0, minimum=0)

        # ---- 调度：窗口轮询（默认） vs 自定义 cron（高级） ----
        self._poll_minutes = _as_int(
            cfg.get("poll_minutes"), DEFAULT_POLL_MINUTES, minimum=1
        )
        self._poll_minutes = min(self._poll_minutes, 30)
        self._draw_window = _as_int(
            cfg.get("draw_window"), DEFAULT_DRAW_WINDOW, minimum=1
        )
        # 旧默认 ±12 视作「未自定义」，升级后自动落到新的 ±10（同 LEGACY_CRON 处理）。
        if self._draw_window == LEGACY_DRAW_WINDOW:
            self._draw_window = DEFAULT_DRAW_WINDOW
        self._draw_window = min(self._draw_window, 15)
        cron = str(cfg.get("cron") or "").strip()
        # 老配置里存的默认值等价于「没自定义」，静默迁移到窗口调度，
        # 否则用户升级后仍被卡在严格的 00/30 分上，正是本次要修的 bug。
        self._cron = "" if cron == LEGACY_CRON else cron

    # ------------------------------------------------------------------
    # 日志出口与宿主回调
    # ------------------------------------------------------------------
    def _log(self, level: str, message: str) -> None:
        """统一日志出口，任何异常都不许冒泡。

        宿主各版本的 ``self.logger`` 行为不一致（有的版本压根没有这个属性），
        因此先试实例属性，再退模块级 logger，都拿不到就静默丢弃。
        """
        sink = None
        try:
            sink = getattr(self, "logger", None)
        except Exception:
            sink = None
        if sink is None:
            sink = _module_logger
        if sink is None:
            return
        try:
            emit = getattr(sink, str(level).lower(), None)
            if not callable(emit):
                emit = getattr(sink, "info", None)
            if callable(emit):
                emit(f"[{self.plugin_name}] {message}")
        except Exception:
            return

    def _derive_base_url(self, site_name: str) -> str:
        """按站点名从宿主站点管理推导域名（``https://domain``），推不出返回空串。"""
        record = _find_site_record(str(site_name or ""))
        return record["domain"] if record else ""

    def _site_options(self) -> List[dict]:
        """给配置页的「站点选择」下拉提供选项（来自宿主站点管理）。"""
        options: List[dict] = []
        seen: set[str] = set()
        try:
            records = _list_site_records()
        except Exception as exc:  # pragma: no cover - 取决于宿主环境
            self._log("debug", f"读取站点列表失败：{exc}")
            records = []
        for record in records:
            name = record["name"]
            if not name or name in seen:
                continue
            seen.add(name)
            domain = record["domain"]
            options.append(
                {
                    "title": f"{name}（{domain}）" if domain else name,
                    "value": name,
                }
            )
        # 保证当前配的站点一定在选项里，否则下拉会显示空白
        current = self._site_name or "hdsky"
        if current not in seen:
            options.insert(0, {"title": current, "value": current})
        return options

    def _cookie_provider(self) -> Optional[str]:
        """从宿主站点管理里**函数式**取 Cookie。

        红线：不落盘、不进日志、不进源码。每次现取，取不到就返回 ``None``，
        由调用方降级为"只提示"。若用户在配置里直接粘贴了 Cookie，则优先用它。
        """
        explicit = str(getattr(self, "_cookie", "") or "").strip()
        if explicit:
            return explicit

        name = str(self._site_name or "").strip()
        domain = str(getattr(self, "_base_url", "") or "").strip()
        if not name and not domain:
            self._log("warning", "未配置站点名，读不到 Cookie")
            return None

        record = _find_site_record(name, domain)
        cookie = (record or {}).get("cookie", "")

        if not cookie:
            for source in _site_sources():
                helper_cookie = getattr(source, "get_cookie", None)
                if not callable(helper_cookie) or inspect.iscoroutinefunction(
                    helper_cookie
                ):
                    continue
                for argument in (name, domain):
                    if not argument:
                        continue
                    try:
                        cookie = str(helper_cookie(argument) or "").strip()
                    except Exception:
                        cookie = ""
                    if cookie:
                        break
                if cookie:
                    break

        if not cookie:
            self._log(
                "warning", f"站点 {name or domain} 的 Cookie 为空，请在站点管理里重新登录"
            )
            return None

        return cookie

    def _on_request(self, url: str, status: int, elapsed: float) -> None:
        """client 每发一次请求回调一次，用于统计当日请求数。"""
        store = self._store
        if store is None:
            return
        try:
            store.record_request()
        except Exception as exc:
            self._log("warning", f"记录请求数失败：{exc}")
            return
        try:
            self._log("debug", f"请求 {mask(url)} -> {status}（{elapsed:.1f}s）")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 宿主契约：状态与配置表单
    # ------------------------------------------------------------------
    def get_state(self) -> bool:
        """返回插件是否可用（V3 契约：**必须是 bool**）。

        宿主会把返回值直接塞进 Pydantic 的 ``state: Optional[bool]`` 字段
        （见 app/core/plugin.py）。这里若返回 ``(bool, str)`` 元组，序列化会
        失败，插件列表/详情/配置页随之整片空白——这正是"点开无配置、无数据"
        的根因之一。且本方法会被高频调用，绝不能在里面读站点 Cookie（会刷屏）。
        """
        if not self._enabled:
            return False
        if not str(self._site_name or "").strip():
            return False
        if not str(self._base_url or "").startswith("http"):
            return False
        if not self._forumids:
            return False
        if self._store is None:
            return False
        return True

    def _state_text(self) -> str:
        """给页面/接口用的可读状态说明（与 :meth:`get_state` 互补）。"""
        if not self._enabled:
            return "插件未启用"
        if not str(self._site_name or "").strip():
            return "未配置站点名"
        if self._store is None:
            return "数据未初始化，请重新保存一次插件配置"
        if self._cookie_provider() is None:
            return "运行中（自动下注已降级为只提示：读不到站点 Cookie）"
        return "运行中（建议即下注）"

    @staticmethod
    def _to_v3_form(fields: List[dict]) -> List[dict]:
        """把内部字段定义转换成 V3 宿主能渲染的 Vuetify JSON（委托给 :mod:`sbzbjz.form`）。"""
        return form.to_v3_form(fields)

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """配置表单。每个 ``id`` 必须与 :meth:`_apply_config` 读取的 key 完全一致。

        表单构建逻辑已抽离到 :mod:`sbzbjz.form`（:func:`form.build_form`），
        这里只负责收集当前运行时值并调用它。契约（36 个键、VSelect 顺序、
        VForm/VRow/VCol 结构）由 ``form`` 模块保证，见其模块文档。
        """
        try:
            site_options = self._site_options()
        except Exception:
            site_options = [
                {"title": self._site_name or "hdsky", "value": self._site_name or "hdsky"}
            ]
        values: Dict[str, Any] = {
            "enabled": self._enabled,
            "notify": self._notify,
            "notify_scope": self._notify_scope,
            "_notify_scope_important": NOTIFY_SCOPE_IMPORTANT,
            "_notify_scope_all": NOTIFY_SCOPE_ALL,
            "only_notify": self._only_notify,
            "auto_bet": self._auto_bet,
            "dry_run": self._dry_run,
            "mark_notice_read": self._mark_notice_read,
            "run_after_save": self._run_after_save,
            "site_name": self._site_name,
            "cookie": self._cookie,
            "base_url": self._base_url,
            "thread_pattern": self._thread_pattern,
            "dice_pattern": self._dice_pattern,
            "settle_pattern": self._settle_pattern,
            "bootstrap_size": self._bootstrap_size,
            "max_pages": self._max_pages,
            "max_threads_per_round": self._max_threads_per_round,
            "max_requests_per_day": self._max_requests_per_day,
            "min_interval": self._min_interval,
            "max_interval": self._max_interval,
            "timeout": self._timeout,
            "failure_limit": self._failure_limit,
            "window": self._window,
            "min_sample": self._min_sample,
            "min_bet": self._min_bet,
            "max_bet": self._max_bet,
            "max_bets_per_day": self._max_bets_per_day,
            "max_stake_per_day": self._max_stake_per_day,
            "stop_loss": self._stop_loss,
            "take_profit": self._take_profit,
            "poll_minutes": self._poll_minutes,
            "draw_window": self._draw_window,
            "cron": self._cron,
        }
        try:
            return form.build_form(
                site_options,
                values,
                plays=list(self._plays),
                forumids=list(self._forumids),
                miss_threshold=self._miss_threshold,
                shunzi=dice.SHUNZI,
                baozi=dice.BAOZI,
                default_miss_threshold=strategy.DEFAULT_MISS_THRESHOLD,
                market_ban_note=str(strategy.MARKET_BAN_NOTE),
            )
        except Exception as exc:  # 兜底：表单构建异常也绝不返回空白配置页
            self._log("error", f"构建配置表单失败，改用最小表单：{exc}")
            return (
                [
                    {
                        "component": "VForm",
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {"model": "enabled", "label": "启用插件"},
                            },
                            {
                                "component": "VTextField",
                                "props": {"model": "site_name", "label": "站点名称"},
                            },
                            {
                                "component": "VTextField",
                                "props": {"model": "forumids", "label": "板块 ID"},
                            },
                        ],
                    }
                ],
                {
                    "enabled": self._enabled,
                    "site_name": self._site_name,
                    "forumids": ",".join(str(i) for i in self._forumids),
                },
            )


    # ======================================================================
    # 页面 / API / 定时 / 命令
    # ======================================================================

    def _cookie_warning_card(self, reason: str = "") -> dict:
        """构造一张「Cookie 可能已失效」的显眼警告卡片（V3 合法：顶层 VCard）。

        设计要求 VAlert 卡片：这里用一张 ``variant="error"`` 的 VCard 包一个
        VAlert 组件，既是显眼红卡，又不破坏「顶层元素一律 VCard」的 V3 渲染边界。
        """
        detail = ("；" + reason) if reason else ""
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "color": "error", "class": "mb-4"},
            "content": [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "error",
                        "variant": "tonal",
                        "icon": "mdi-alert-octagon",
                        "title": "警告：当前 Cookie 可能已失效，请重新登录",
                        "text": "抓取到的页面疑似站点登录页，采集与下注都会失败。"
                        "请到「站点管理」重新登录以刷新 Cookie。" + detail,
                    },
                }
            ],
        }

    def _detect_cookie_invalid(self) -> str:
        """在「无任何历史数据」时试探性抓一次首页，判断是否已落到登录页。

        仅当拿不到历史（``history`` 为空）时才有意义：正常已登录运行必然采到
        过开奖记录。抓回的页面若带明显登录页特征（``登录`` 字样），返回一句
        原因串；否则返回空串。全程吞掉所有异常——详情页渲染绝不能因探测失败而崩。
        """
        client = self._client
        if client is None:
            return ""
        try:
            page = client.fetch_home()
        except Exception:
            return ""
        text = page or ""
        if not text:
            return ""
        # 已登录页通常带「退出/欢迎回来/积分」等；登录页则满屏「登录」。
        if "登录" in text and (
            "takelogin" in text.lower()
            or "login.php" in text.lower()
            or "用户名" in text
            or "密码" in text
            or "还没有账号" in text
        ):
            return "首页返回了登录页特征字符（出现「登录」字样）"
        return ""

    def get_page(self) -> List[dict]:
        """详情页面：账户（用户名/魔力值）+ 周期战绩矩阵 + 本轮决策建议 +
        近期开奖走势 + 命中统计 + 返还率对照 + 风险声明。

        页面拼装逻辑集中在 :mod:`sbzbjz.ui`（设计系统 + ``build_page``）。这里
        只负责采集数据并交给它渲染；任何一步取数失败都退化为优雅空状态，且
        始终返回**合法的 VCard 列表**（V3 渲染边界：顶层元素一律 VCard）。
        """
        try:
            history = self._store.history() if self._store is not None else []
        except Exception:
            history = []
        # Cookie 失效监测：history 为空时抓首页探一次，若返回登录页就置顶红警。
        cookie_alert = ""
        if not history:
            cookie_alert = self._detect_cookie_invalid()
        try:
            summary = strategy.summarize(history, self._window)
            state = self._store.summary() if self._store is not None else {}
            profile = self._store.profile() if self._store is not None else {}
            periods = self._store.period_stats() if self._store is not None else {}
        except Exception as exc:
            self._log("warning", f"页面数据读取失败：{exc}")
            summary = strategy.summarize([], self._window)
            state, profile, periods = {}, {}, {}

        try:
            cards = ui.build_page(
                history=history,
                summary=summary,
                state=state,
                profile=profile,
                periods=periods,
                last_result=self._last_result or {},
                thresholds=dict(self._miss_threshold or {}),
                min_sample=int(self._min_sample or 0),
                bootstrap_size=int(self._bootstrap_size or 0),
                stop_loss=int(self._stop_loss or 0),
                take_profit=int(self._take_profit or 0),
                enabled=bool(self._enabled),
                last_error=str(self._last_error or ""),
            )
            if cookie_alert:
                cards = [self._cookie_warning_card(cookie_alert)] + list(cards)
            return cards
        except Exception as exc:  # 兜底：渲染异常也绝不返回空白/非法组件树
            self._log("error", f"构建详情页失败：{exc}")
            return [
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "mb-4"},
                    "content": [
                        {
                            "component": "VCardText",
                            "text": f"详情页渲染失败：{exc}",
                        }
                    ],
                }
            ]

    def get_api(self) -> List[dict]:
        """只读接口为主；手动触发接口也不直接下注，只生成建议。"""
        return [
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "运行状态与当日风控快照",
            },
            {
                "path": "/history",
                "endpoint": self.api_history,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "最近的开奖记录（最新在前）",
            },
            {
                "path": "/stats",
                "endpoint": self.api_stats,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "命中统计与返还率对照",
            },
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "auth": "apikey",
                "summary": "触发一轮采集与建议（不会绕过风控开关）",
            },
            {
                "path": "/resume",
                "endpoint": self.api_resume,
                "methods": ["POST"],
                "auth": "apikey",
                "summary": "解除当日停止并触发一轮（清掉「连续失败」停盘态）",
            },
            {
                "path": "/settle",
                "endpoint": self.api_settle,
                "methods": ["POST"],
                "auth": "apikey",
                "summary": "立刻按已采集的开奖结果结算全部待开奖注（不发请求、不等轮次）",
            },
        ]

    def api_status(self) -> Dict[str, Any]:
        try:
            state = self._store.summary() if self._store is not None else {}
        except Exception as exc:
            return {"success": False, "message": str(exc), "data": {}}
        return {
            "success": True,
            "message": "",
            "data": {
                "state": self.get_state(),
                "state_text": self._state_text(),
                "enabled": self._enabled,
                "only_notify": self._only_notify,
                "auto_bet": self._auto_bet,
                "dry_run": self._dry_run,
                "day": state.get("day") or {},
                "totals": state.get("totals") or {},
                "consecutive_failures": state.get("consecutive_failures") or 0,
                "last_error": state.get("last_error") or self._last_error,
                "last_result": self._last_result,
            },
        }

    def api_history(self) -> Dict[str, Any]:
        try:
            history = self._store.history() if self._store is not None else []
        except Exception as exc:
            return {"success": False, "message": str(exc), "data": []}
        return {"success": True, "message": "", "data": history[: self._window or 800]}

    def api_stats(self) -> Dict[str, Any]:
        try:
            history = self._store.history() if self._store is not None else []
        except Exception:
            history = []
        return {
            "success": True,
            "message": "",
            "data": strategy.summarize(history, self._window),
        }

    def api_run(self) -> Dict[str, Any]:
        """异步触发，避免 HTTP 请求被限速等待阻塞到超时。"""
        with self._lock:
            busy = self._running
        if busy:
            return {"success": False, "message": "上一轮尚未结束", "data": {}}
        threading.Thread(
            target=self._run_round, kwargs={"trigger": "api"}, daemon=True
        ).start()
        return {"success": True, "message": "已触发一轮，结果请查 /status", "data": {}}

    def api_resume(self) -> Dict[str, Any]:
        """解除「当日已停止」并立刻触发一轮，用于修复停盘后当天恢复。"""
        if self._store is None:
            return {"success": False, "message": "存储未就绪", "data": {}}
        self._store.clear_halt()
        try:
            self._store.save()
        except Exception as exc:
            self._log("warning", f"解除停盘后落盘失败：{exc}")
        with self._lock:
            busy = self._running
        if busy:
            return {
                "success": True,
                "message": "已解除当日停止；上一轮仍在跑，跑完自动接续",
                "data": {},
            }
        threading.Thread(
            target=self._run_round, kwargs={"trigger": "resume"}, daemon=True
        ).start()
        return {"success": True, "message": "已解除当日停止并触发一轮", "data": {}}

    def api_settle(self) -> Dict[str, Any]:
        """立刻做一次「离线结算」，不等整轮扫描。

        为什么需要它：结算原先排在整轮末尾，而一轮扫描在站点限流下可能跑
        十几分钟（min_interval 10–30 秒），装完新版本后「待开奖」会长时间不动，
        看起来就像没修好。这个接口只读已落盘的开奖结果，零网络请求，毫秒级返回。
        """
        store = self._store
        if store is None:
            return {"success": False, "message": "存储未就绪", "data": {}}
        # 先留一份「结算前」的现场：待结算帖子的 tid、是否落在开奖历史里。
        # 结算结果为 0 时，这些字段能立刻回答「是 tid 对不上，还是根本没开奖」。
        drawn = self._drawn_map(store)
        tids = sorted(drawn)
        try:
            pending_items = store.pending_settle(include_give_up=True)
        except Exception:
            pending_items = []
        sample: list[dict[str, Any]] = []
        matched = 0
        for item in pending_items:
            try:
                tid = int(item.get("tid") or 0)
            except (TypeError, ValueError):
                continue
            in_hist = tid in drawn
            if in_hist:
                matched += 1
            if len(sample) < 40:
                sample.append(
                    {
                        "tid": tid,
                        "play": item.get("play"),
                        "bet": item.get("bet"),
                        "bet_at": item.get("bet_at"),
                        "give_up": bool(item.get("settle_give_up")),
                        "in_history": in_hist,
                    }
                )
        try:
            before = int((store.summary() or {}).get("pending_settle") or 0)
        except Exception:
            before = -1
        try:
            settled = self._settle_offline(store)
        except Exception as exc:
            return {"success": False, "message": f"离线结算失败：{exc}", "data": {}}
        try:
            # 结算后重算 day 块：清掉历史遗留的「往日旧账污染」，让本次返回的
            # totals 与今日盈亏立刻对上账。
            store.sync_day_from_ledger()
        except Exception as exc:
            self._log("warning", f"同步今日统计失败：{exc}")
        try:
            summ = store.summary() or {}
            after = int(summ.get("pending_settle") or 0)
            totals = dict(summ.get("totals") or {})
        except Exception:
            after, totals = -1, {}
        return {
            "success": True,
            "message": f"离线结算 {settled} 笔（待开奖 {before} → {after}）",
            "data": {
                "settled": settled,
                "pending_before": before,
                "pending_after": after,
                "pending_records": len(pending_items),
                "pending_match_history": matched,
                "history_count": len(drawn),
                "history_tid_min": tids[0] if tids else None,
                "history_tid_max": tids[-1] if tids else None,
                "pending_sample": sample,
                "totals": totals,
            },
        }

    def _cron_tick(self) -> Dict[str, Any]:
        """定时回调：先过窗口闸门，不在开奖窗口就零请求直接返回。

        配置里填了自定义 cron 时完全交给用户；窗口模式下即便 trigger 已经
        按分钟表生成，这里再判一次，防止宿主调度实现差异导致空跑烧配额。
        """
        if not self._cron and not _in_draw_window(window=self._draw_window):
            return {"ok": True, "skipped": True, "reason": "不在开奖窗口内"}
        return self._run_round("cron")

    def get_service(self) -> List[dict]:
        """注册公共定时任务；宿主没有 APScheduler 时静默降级。"""
        if not self._enabled:
            return []
        if not _HAS_CRON:
            self._log("warning", "宿主未提供 CronTrigger，定时服务未注册")
            return []
        trigger = None
        if self._cron:
            # 高级模式：用户写的 5 段 cron 说了算
            try:
                trigger = CronTrigger.from_crontab(self._cron, timezone=_CN_TZ)
            except Exception:
                try:
                    trigger = CronTrigger.from_crontab(self._cron)
                except Exception as exc:
                    self._log("error", f"cron 表达式无效（{self._cron}）：{exc}")
                    return []
        else:
            # 默认模式：整点/半点附近、按 poll 步进的分钟表
            try:
                minutes = ",".join(
                    str(m) for m in _draw_minutes(self._poll_minutes, self._draw_window)
                )
                trigger = CronTrigger.from_crontab(
                    f"{minutes} * * * *", timezone=_CN_TZ
                )
            except Exception as exc:
                self._log("error", f"生成开奖窗口调度失败：{exc}")
                # 兜底：退化为每分钟唤醒，再由 _cron_tick 的闸门过滤
                try:
                    trigger = CronTrigger.from_crontab("* * * * *", timezone=_CN_TZ)
                except Exception:
                    return []
        return [
            {
                "id": "SbzbjzTimer",
                "name": "逮顺捉豹 定时采集与建议",
                "trigger": trigger,
                "func": self._cron_tick,
                "kwargs": {},
            }
        ]

    def get_command(self) -> List[dict]:
        if not _HAS_EVENTS:
            return []
        return [
            {
                "cmd": "/sbzbjz",
                "event": EventType.PluginAction,
                "desc": "逮顺捉豹：立即执行一轮采集与建议",
                "category": "站点",
                "data": {"action": "run_round"},
            }
        ]

    @_register_action
    def run_command(self, event) -> None:
        """响应 ``/sbzbjz``。**必须**校验 action，否则会响应别的插件的命令。"""
        try:
            data = getattr(event, "event_data", None) or {}
            if not isinstance(data, dict) or data.get("action") != "run_round":
                return
            if not self._enabled or self._store is None:
                return
            threading.Thread(
                target=self._run_round, kwargs={"trigger": "command"}, daemon=True
            ).start()
        except Exception as exc:
            self._log("warning", f"命令处理失败：{exc}")

    # ======================================================================
    # 主循环
    # ======================================================================

    def _start_bootstrap_if_needed(self) -> bool:
        """插件启动后后台补样本；已抓满或已有线程在跑就不重复起。

        Returns:
            True 表示本次确实启动了 bootstrap 线程。
        """
        if not self._enabled or self._store is None:
            return False
        try:
            if len(self._store.history()) >= int(self._bootstrap_size):
                return False
        except Exception:
            return False
        with self._lock:
            if self._bootstrap_thread is not None and self._bootstrap_thread.is_alive():
                return False
            self._bootstrap_thread = threading.Thread(
                target=self._bootstrap_worker,
                name="sbzbjz-bootstrap",
                daemon=True,
            )
            self._bootstrap_thread.start()
            return True

    def _kick_run(self, trigger: str = "manual") -> None:
        """后台触发一轮，已在跑则跳过。用于「保存后运行一次」等场景。"""
        with self._lock:
            if self._running:
                return
        try:
            threading.Thread(
                target=self._run_round, kwargs={"trigger": trigger}, daemon=True
            ).start()
        except Exception as exc:
            self._log("warning", f"触发一轮失败：{exc}")

    def _refresh_profile(self, force: bool = False, store=None, client=None) -> None:
        """抓首页用户条，缓存「用户名 / 魔力值」供详情页展示。

        10 分钟内不重复抓，避免每轮都多打一次首页。抓取失败只是跳过，
        绝不影响主流程。
        """
        store = store if store is not None else self._store
        client = client if client is not None else self._client
        if store is None or client is None:
            return
        now_mono = time.monotonic()
        if not force and (now_mono - float(getattr(self, "_profile_at", 0.0))) < 600.0:
            return
        try:
            raw = client.fetch_home()
        except AuthError as exc:
            # 用户条抓取失败不致命：真正需要鉴权的抓取在后面，会把 Cookie 问题暴露出来
            self._log("debug", f"读取用户条鉴权失败（稍后主流程会处理）：{exc}")
            return
        except QuotaExceeded:
            self._log("debug", "读取用户条时配额已用尽，跳过本次资料刷新")
            return
        except Exception as exc:
            self._log("debug", f"读取用户条失败：{exc}")
            return
        info = parsers.extract_userbar(raw)
        if info.get("username") or info.get("magic") is not None:
            try:
                store.set_profile(
                    info.get("username") or "",
                    info.get("magic"),
                    info.get("magic_text") or "",
                )
                self._profile_at = now_mono
            except Exception as exc:
                self._log("debug", f"缓存用户条失败：{exc}")

    def _bootstrap_worker(self) -> None:
        """连续调用轻量轮次直到样本补齐。任一失败或无新帖即停，交给 cron。

        每轮之间若开奖窗口有补跑在等，就让出互斥锁并等补跑先完成——
        否则 bootstrap 会连着占锁，把整点/半点的实时采集全部饿死。
        """
        self._log("info", "后台样本补齐启动")
        store = self._store
        while not self._stop_event.is_set() and self._enabled and store is not None:
            try:
                if len(store.history()) >= int(self._bootstrap_size):
                    break
            except Exception:
                break
            # 让补跑优先：等待正在跑的补跑线程结束，再决定是否继续补样本
            with self._lock:
                catchup = self._catchup_thread
            if catchup is not None and catchup.is_alive():
                self._log("info", "开奖窗口有补跑在进行，样本补齐暂让")
                catchup.join(timeout=120)
                continue
            result = self._run_round("bootstrap")
            if not result.get("ok") or int(result.get("new_records") or 0) <= 0:
                break
        self._log("info", "后台样本补齐结束（或已交由定时轮次继续）")

    def _can_bet(self) -> Tuple[bool, str]:
        """唯一硬闸：读得到站点 Cookie 就回帖，读不到才降级只提示。

        策略一旦给出建议即回帖下注（建议即下注），不再有「只提示不下注」
        这类静默空转路径；``only_notify`` / ``auto_bet`` / ``dry_run`` 三个
        开关保留在表单里只是兼容旧配置，不再拦截回帖。
        """
        if self._cookie_provider() is None:
            return False, "读不到站点 Cookie"
        return True, ""

    def _log_page_probe(self, label: str, html: str, keyword: str = "下注") -> None:
        """把一次页面结构诊断写进日志；同类页面每个进程只写一次。

        为什么要这个：站点（含用户自己装的脚本）把回复区做成了纯 JS 面板，
        「帖子页里没有 formhash」这件事光靠猜会来回错好几轮。把**抓回来的原文**
        有哪些表单、input 名、textarea、令牌字段、脚本一次打全，一轮就能定位。
        """
        if label in self._probed:
            return
        self._probed.add(label)
        try:
            self._log("info", f"[站点探针] {label}｜" + page_probe_hint(html, keyword=keyword))
            # 回复页是下注的必经入口，光有「有哪些 input 名」还不够——
            # 必须看清 compose 表单里所有 hidden 字段（浏览器到底提交了什么）。
            if self._probed_compose:
                return
            hint = compose_form_hint(html)
            if "compose" in hint:
                self._probed_compose = True
                self._log("info", f"[站点探针] {label}｜{hint}")
        except Exception:
            pass

    def _ensure_formhash(self, tid: int, client=None, forumid: Optional[int] = None) -> str:
        """拿到本次回帖可用的 ``formhash``；实在拿不到返回空串。

        查找顺序：内存缓存 → **回复表单页**（``?action=reply``）→ 帖子详情页 →
        首页/控制面板兜底。``forumid`` 为该帖真实所属板块，缺省时退回第一个配置板块。

        为什么把回复表单页放第一位：NexusPHP 只在**真正带表单**的页面上渲染
        ``formhash``。2026-12-05 在实站日志里连了十几轮：

            帖子 86293 取不到 formhash｜帖子页 页面长度 41804，全文一次都没
            出现 formhash 字样；index.php 页面长度 53144，全文一次都没出现
            formhash 字样；usercp.php 页面长度 19076，全文一次都没出现

        —— 列表页、帖子页、首页、控制面板全都不带令牌（站点关了快捷回复框），
        所以「换几个页面碰运气」的思路本身就不成立，必须直接抓回复表单页。
        formhash 按用户 secret 计算，**同一会话内任取一处即可**，所以从
        回复页拿到之后照样能过帖子页的校验。
        """
        key = int(tid)
        cached = self._formhash_cache.get(key) or self._formhash_cache.get(0)
        if cached:
            return cached
        # 本站在整站范围内都不渲染 formhash（已用探针连续验证），而空令牌是**能**发出去的。
        # 所以一旦确认过"哪都找不到"，就不要再为每注白发 3-4 次请求——那 80 秒的
        # 延迟正是帖子被自动锁定的元凶（17:53:16 抓回复页 → 17:54:36 才发出去）。
        if self._formhash_absent:
            return ""
        client = client if client is not None else self._client
        if client is None:
            return ""

        fid = int(forumid) if forumid is not None else int(self._forumids[0])
        hints: List[str] = []
        attempts: List[tuple[str, Callable[[], str]]] = [
            ("回复页", lambda: client.fetch_reply_page(key, forumid=fid)),
            ("帖子页", lambda: client.fetch_thread(key, forumid=fid)),
        ]
        for path in FORMHASH_FALLBACK_PATHS:
            attempts.append((path, lambda p=path: client.fetch_home(path=p)))

        for label, fetch in attempts:
            if self._stop_event.is_set():
                return ""
            try:
                page = fetch()
            except (AuthError, QuotaExceeded):
                raise
            except Exception as exc:
                hints.append(f"{label} 抓取失败：{exc}")
                continue
            found = find_formhash(page)
            if found:
                self._formhash_cache[key] = found
                self._formhash_cache[0] = found
                if label != "回复页":
                    self._log("info", f"帖子 {key} 的 formhash 取自 {label}")
                return found
            if label in ("回复页", "帖子页"):
                # 这两页是下注必经之路，取不到令牌时把它们的结构打进日志
                self._log_page_probe(f"{label} {key}", page, keyword="快速回复")
            hints.append(f"{label} " + formhash_hint(page))

        # 这条日志要能一眼区分「页面里压根没这个词」和「有但认不出来」，
        # 否则下一轮还是只能靠猜。
        self._log("warning", f"帖子 {key} 取不到 formhash｜" + "；".join(hints))
        # 全站都没有令牌：记下来，后续直接用空令牌发，别再重复白跑这几趟
        self._formhash_absent = True
        return ""

    def _pick_open_target(self, client=None) -> Tuple[int, int]:
        """**现抓**板块列表，返回此刻唯一还能下注的帖子 ``(tid, forumid)``；没有则 ``(0, 0)``。

        为什么不能复用本轮早先的候选：帖子到点会被自动锁定，而本轮扫描
        用的列表/详情页可能是几分钟前抓的。2026-12-05 的日志实证——

            17:51:53 抓列表（86300 当时尚未开奖）
            17:54:36 往 86300 回帖 → 「该主题已被锁定」

        所以下注前必须重新看一次列表：含「本轮开奖」且**没有**骰子结果的那一行
        才是正在收注的帖子（开奖即锁帖并补上 ``【 大 6,4,6 】``）。

        多板块：**遍历 ``self._forumids`` 所有板块列表**，而不只是第 0 个，
        否则只配置了第二个板块时永远找不到可下注帖；命中即返回它所属的 forumid。
        """
        client = client if client is not None else self._client
        if client is None:
            return 0, 0
        for forumid in self._forumids:
            try:
                raw = client.fetch_list(int(forumid), page=0)
            except (AuthError, QuotaExceeded):
                raise
            except Exception as exc:
                self._log("warning", f"现抓板块 {forumid} 列表页失败，改看下一个板块：{exc}")
                continue
            tid = parsers.parse_open_target(raw)
            if tid and self._store is not None and self._store.is_bet_blocked(int(tid)):
                # 该帖此前回帖命中「锁定/无权」已被标记不可回，直接跳过看下一个板块，
                # 免得每轮都往同一个锁死帖里白发一次请求。
                self._log(
                    "info",
                    f"板块 {forumid} 现抓可下注帖 {tid} 已被标记为不可回帖，跳过",
                )
                continue
            if tid:
                self._log("info", f"现抓板块 {forumid} 列表确认可下注帖：{tid}")
                return int(tid), int(forumid)
        self._log("warning", "现抓列表里没有可下注帖（本轮都已开奖/锁定）")
        return 0, 0

    def _find_pending_target(self, candidates, client=None) -> Tuple[int, int]:
        """按列表顺序确认「尚未开奖、可下注」的帖子，返回 ``(tid, forumid)``；找不到返回 ``(0, 0)``。

        为什么需要这层兜底：``_scan_thread`` 只在本轮**预算内**扫到的帖子里
        记录 bet_targets，而待扫队列是 ``random.shuffle`` 过的。样本一多，
        整轮可能都碰不到那条正在接受下注的新帖，于是就出现「有建议、没地方
        回帖、静默不下注」——这正是用户反复看到的那个现象。

        这里按列表页顺序（最新在前）补确认最多 3 条，命中即返回，并顺手缓存
        formhash，真正回帖时不必再请求一次。

        ``candidates`` 既接受 ``(tid, forumid)`` 元组，也接受裸 ``tid``
        （裸 tid 时 forumid 退回第一个配置板块）。
        """
        client = client if client is not None else self._client
        if client is None:
            return 0, 0
        normalized: List[Tuple[int, int]] = []
        for item in list(candidates or [])[:3]:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                try:
                    tid_v, fid_v = int(item[0]), int(item[1])
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    tid_v = int(item)
                except (TypeError, ValueError):
                    continue
                fid_v = int(self._forumids[0])
            if tid_v > 0:
                normalized.append((tid_v, fid_v))
        for tid, fid in normalized:
            try:
                raw = client.fetch_thread(tid, forumid=fid)
            except (AuthError, QuotaExceeded):
                raise
            except Exception as exc:
                self._log("warning", f"确认帖子 {tid} 能否下注失败：{exc}")
                continue
            formhash = find_formhash(raw)
            if formhash:
                self._formhash_cache[tid] = formhash
                self._formhash_cache[0] = formhash
            if parsers.looks_pending(raw):
                self._log("info", f"兜底找到可下注帖 {tid}（尚未开奖）")
                return tid, fid
        return 0, 0

    def _reply_bet_with_fallback(
        self,
        bet_text: str,
        target: int,
        target_fid: int,
        candidates: List[int],
        fid_by_tid: Dict[int, int],
        store,
        client,
    ) -> Tuple[bool, int, int, str, bool]:
        """按候选顺序回帖；遇「锁定/无权」就把该帖标记并换下一个，遇其它拒绝即停。

        设计要点：
        * **换帖而不误伤**：只有「帖子本身不可回（锁定/无权）」才顺延到下一个
          候选；网络错误/未知拒绝一律停手，绝不乱往别的帖子里回。
        * **现抓兜底**：候选全被锁时，重新现抓一次板块列表，取一个全新的开放帖
          再试一次——这正是「开奖即锁帖」最常见的场景（本轮列表已过期）。
        * **不误记失败**：全部尝试都是「帖子不可用」时，返回
          ``only_unavailable=True``，上层据此**不**计入连续失败/停盘（这不是故障）。

        Returns:
            ``(sent, final_tid, final_fid, last_verdict, only_unavailable)``
        """
        tried: List[int] = []
        last_verdict = ""

        def _attempt(tid_try: int, cand_fid: int) -> Tuple[bool, str]:
            formhash = (
                self._formhash_cache.get(tid_try) or self._formhash_cache.get(0) or ""
            )
            resp = client.reply_bet(tid_try, bet_text, formhash, forumid=cand_fid)
            ok, verdict = reply_result(resp, bet_text)
            if ok:
                return True, verdict
            # 令牌类拒绝才值得去找一次令牌重试
            if ("来路不明" in verdict or "formhash" in verdict) and not formhash:
                fh = self._ensure_formhash(tid_try, client, forumid=cand_fid)
                if fh:
                    resp = client.reply_bet(tid_try, bet_text, fh, forumid=cand_fid)
                    ok, verdict = reply_result(resp, bet_text)
                    if ok:
                        return True, verdict
            return False, verdict

        # 第一轮：本轮发现的可下注候选（跳过已下过注 / 已标记不可回的）
        for tid_try in candidates:
            tid_try = int(tid_try)
            if tid_try in tried:
                continue
            if store.is_bet_blocked(tid_try) or store.is_settled_or_submitted(tid_try):
                continue
            tried.append(tid_try)
            cand_fid = fid_by_tid.get(tid_try, int(target_fid) or 0)
            ok, verdict = _attempt(tid_try, cand_fid)
            if ok:
                return True, tid_try, cand_fid, verdict, False
            last_verdict = verdict
            if is_thread_unavailable(verdict):
                store.mark_bet_blocked(tid_try, verdict, forumid=cand_fid)
                self._log(
                    "warning",
                    f"帖子 {tid_try} 不可回帖（锁定/无权），已标记并换下一个候选",
                )
                continue
            # 非「帖子不可用」：这一轮不再换帖，避免乱发
            self._log("warning", f"帖子 {tid_try} 回帖未被接受：{verdict}")
            return False, tid_try, cand_fid, verdict, False

        # 第二轮：候选都用完（或全被锁）→ 现抓列表取一个全新的开放帖再试一次
        if not last_verdict or is_thread_unavailable(last_verdict):
            fresh_tid, fresh_fid = self._pick_open_target(client)
            if (
                fresh_tid
                and int(fresh_tid) not in tried
                and not store.is_bet_blocked(int(fresh_tid))
                and not store.is_settled_or_submitted(int(fresh_tid))
            ):
                tried.append(int(fresh_tid))
                ok, verdict = _attempt(int(fresh_tid), int(fresh_fid))
                if ok:
                    return True, int(fresh_tid), int(fresh_fid), verdict, False
                last_verdict = verdict
                if is_thread_unavailable(verdict):
                    store.mark_bet_blocked(
                        int(fresh_tid), verdict, forumid=int(fresh_fid)
                    )
                    self._log(
                        "warning",
                        f"现抓目标 {fresh_tid} 也不可回帖（锁定/无权），本轮放弃下注",
                    )
                else:
                    return False, int(fresh_tid), int(fresh_fid), verdict, False

        # 没尝试过任何帖（候选全被标记/已下注）也视为「无开放帖」，不算故障
        only_unavailable = (not last_verdict) or is_thread_unavailable(last_verdict)
        return False, int(target), int(target_fid), last_verdict, only_unavailable

    def _finish(self, out: Dict[str, Any], ok: bool, message: str) -> Dict[str, Any]:
        out["ok"] = bool(ok)
        out["message"] = str(message)
        out["finished_at"] = _fmt_dt(_now())
        self._last_result = out
        self._last_error = "" if ok else str(message)
        # 只在「插件在跑却出问题」时推；没启用就不吵（那条不是错误，是状态）。
        if not ok and self._enabled:
            self._notify_error(str(message))
        self._log(
            "info" if ok else "warning",
            "轮次结束：{}（扫描 {}，新增 {}，结算 {})".format(
                message,
                out.get("scanned", 0),
                out.get("new_records", 0),
                out.get("settled", 0),
            ),
        )
        return out

    def _discover_tids(
        self, pages: int | None = None, store=None, client=None
    ) -> List[Tuple[int, int]]:
        """列表页只负责发现 tid，绝不在这里解析骰子。

        首次补样本时会临时多翻几页；平时只翻配置页数，省请求。

        Returns:
            ``[(tid, forumid), ...]``——发现每个 TID 的同时把它所属的板块 ID
            一并绑定。多板块配置下，后续抓详情 / 结算 / 回帖都必须用**这个
            帖子真实所属的 forumid**，而不是硬编码第 0 个板块，否则详情 URL
            里的 ``fid`` 会与帖子真实板块对不上（站点按板块过滤会抓空）。
        """
        client = client if client is not None else self._client
        if client is None:
            return []
        ordered: List[Tuple[int, int]] = []
        seen: set[int] = set()
        page_limit = max(1, int(pages if pages is not None else self._max_pages))
        req_limit = int(self._max_requests_per_day)
        # 连续「有帖子链接但都不是骰子帖」的页数。允许中间零星夹着公告/非骰子帖，
        # 只有连续 MISS 达到阈值才判定真的翻过了骰子帖区域，停止翻页。
        MAX_CONSECUTIVE_MISS = 5
        for forumid in self._forumids:
            consecutive_miss = 0
            for page in range(0, page_limit):
                if self._stop_event.is_set():
                    break
                if req_limit > 0 and client.daily_count >= req_limit:
                    self._log("info", "列表页翻页时当日请求配额已用尽，停止翻页")
                    break
                try:
                    raw = client.fetch_list(int(forumid), page)
                except (AuthError, QuotaExceeded):
                    raise
                except Exception as exc:
                    self._log("warning", f"板块 {forumid} 第 {page} 页抓取失败：{exc}")
                    break
                self._log_page_probe(f"板块 {forumid} 列表页", raw)
                try:
                    # 只认标题含「本轮开奖」的骰子帖，过滤掉置顶公告/失物认领/
                    # 喜报分享等非骰子帖和 ?topicid=X&page=N 分页链接，
                    # 否则它们会当成骰子帖去抓详情、解析必然失败、污染失败计数。
                    refs = parsers.extract_thread_refs(
                        raw, self._thread_pattern, require_text="本轮开奖"
                    )
                except parsers.ParseError:
                    # 区分两种「没抽到骰子帖」：
                    # 1) 整页连一条帖子链接都没有 = 真的翻到尽头，立即停。
                    # 2) 页面还有帖子链接、只是这一页恰好全是公告/非骰子帖——可能是
                    #    骰子帖之间夹了零星置顶，不该立刻停，累计连续失败到阈值再停。
                    try:
                        parsers.extract_tids(raw, self._thread_pattern)
                    except parsers.ParseError:
                        self._log("info", f"板块 {forumid} 第 {page} 页已到尽头（无帖子链接），停止翻页")
                        break
                    consecutive_miss += 1
                    self._log(
                        "info",
                        f"板块 {forumid} 第 {page} 页无骰子帖（连续 {consecutive_miss}"
                        f"/{MAX_CONSECUTIVE_MISS}），继续翻页",
                    )
                    if consecutive_miss >= MAX_CONSECUTIVE_MISS:
                        self._log(
                            "info",
                            f"板块 {forumid} 连续 {MAX_CONSECUTIVE_MISS} 页无骰子帖，停止翻页",
                        )
                        break
                    continue
                consecutive_miss = 0
                for tid, _title in refs:
                    if tid not in seen:
                        seen.add(tid)
                        ordered.append((tid, int(forumid)))
        return ordered

    def _settle_pending(self, store=None, client=None) -> int:
        """结算已下注但还没开奖的帖子。

        两条路径，先确定性、后网络：

        1. :meth:`_settle_by_history`：直接拿**已采集到的开奖结果**判定输赢。
           结果一旦落盘就不会再变，且不需要网络，是主路径。
        2. 帖子里的「评分总和」：补充那些开奖结果还没采到、但帖子里已经
           打了分的注。

        旧版只有第 2 条路。站点对输的注不写评分（或不写负数评分）时，
        这些注就永远停在「待开奖」、战绩恒为 0——这正是 72 笔下注 0 胜 0 负的根因。
        """
        store = store if store is not None else self._store
        client = client if client is not None else self._client
        if store is None or client is None:
            return 0
        username = str((store.profile() or {}).get("username") or "")
        # 主路径：按开奖结果离线判定（含早先被「放弃网络轮询」的积压注）。
        # 离线结算纯本地内存、不发请求，**单独计数**，不占用网络抓取配额：
        # 否则积压多时一批离线结算就能把 SETTLE_MAX_PER_ROUND 吃满，导致本轮
        # 一次网络补结算都不做；反过来，离线结算再多也不该把网络循环饿死。
        offline_settled = self._settle_offline(store)
        net_settled = 0
        for item in store.pending_settle():
            tid = int(item.get("tid") or 0)
            if tid <= 0:
                continue
            if net_settled >= SETTLE_MAX_PER_ROUND:
                # 网络补结算按「自身抓取次数」限制；积压多时分批，剩下下一轮继续。
                self._log(
                    "info",
                    f"本轮已网络补结算 {net_settled} 笔，剩余待结算留到下一轮",
                )
                break
            # 只认**自己那一楼**的评分：同帖别人的评分（本插件经常和别人一起押）
            # 绝不能算到我们账上。定位靠下注正文，用户名做二次确认。
            bet_text = str(item.get("bet_text") or "").strip()
            if not bet_text:
                play = str(item.get("play") or "").strip()
                amount = int(item.get("bet") or 0)
                bet_text = f"{play} {amount}".strip() if play else ""
            fid = self._forumid_of(item)
            try:
                raw = client.fetch_thread(
                    tid,
                    forumid=fid,
                    timeout=SETTLE_FETCH_TIMEOUT,
                    max_retry=SETTLE_FETCH_RETRY,
                )
            except (AuthError, QuotaExceeded):
                raise
            except Exception as exc:
                # 关键：结算抓取超时/网络抖动**绝不能**计入「连续失败」停盘计数。
                # 旧版正是在这里调用 record_error，把这类瞬时网络故障当成解析
                # 失败不断累加，最终触发 halt_day（「连续失败 N 次，当日已停止」），
                # 而停盘时结算又整个不跑——67 笔下注因此永远算不出输赢、战绩恒为 0。
                # 现在只记录一次「结算尝试」，并在反复失败/账龄过长后放弃该注。
                gave_up = store.record_settle_attempt(
                    tid, SETTLE_GIVE_UP_AFTER
                )
                self._log(
                    "warning",
                    f"帖子 {tid} 结算轮询失败：{exc}"
                    + ("，已放弃该注（不再重试）" if gave_up else ""),
                )
                continue
            result = parsers.extract_settle_for_bet(
                raw, bet_text, self._settle_pattern, username=username
            )
            probe_raw = raw
            if result is None:
                # 关键：一局下注常有二三十人，每页只放 10 楼，我们的回复和紧跟着
                # 的【评分】都在**后面的页**。只抓第一页的结果是「楼层 10 个、
                # 含正文的楼层 0 个」——帖子早开奖了，插件却一直报「待开奖」。
                last = parsers.extract_last_page(raw)
                tried = 0
                for page in range(last, 0, -1):
                    if tried >= SETTLE_MAX_EXTRA_PAGES:
                        break
                    tried += 1
                    try:
                        page_raw = client.fetch_thread(
                            tid,
                            page=page,
                            forumid=fid,
                            timeout=SETTLE_FETCH_TIMEOUT,
                            max_retry=SETTLE_FETCH_RETRY,
                        )
                    except (AuthError, QuotaExceeded):
                        raise
                    except Exception:
                        # 单页抓失败不中断整轮，下一轮还会再来
                        break
                    probe_raw = page_raw
                    result = parsers.extract_settle_for_bet(
                        page_raw, bet_text, self._settle_pattern, username=username
                    )
                    if result is not None:
                        break
            if result is None:
                # 一直结算不了就把现场摊开：楼层数、评分出现几次、命中没有。
                # 没有这行日志，下一轮还是只能靠猜「到底哪一步没对上」。
                self._log_settle_probe(tid, probe_raw, bet_text)
                # 抓到了页面但匹配不到评分，也算一次失败尝试；反复失败/账龄过长
                # 就放弃该注，避免它每轮都占着批次却永远结算不了。
                gave_up = store.record_settle_attempt(tid, SETTLE_GIVE_UP_AFTER)
                if gave_up:
                    self._log("warning", f"帖子 {tid} 多次匹配不到结算评分，已放弃该注")
                continue
            # record_settle 内部会同步 day/totals 并把线程置为 ST_SETTLED
            store.record_settle(tid, result[0], result[1])
            net_settled += 1
            self._log("info", f"帖子 {tid} 已结算：{result[0]} {result[1]} 魔力")
            # 只在真正中奖时推一条；输的那局静默，避免每局都响一次。
            if result[0] == "win":
                self._notify_win(item, result[1], store=store)
        # 返回总结算笔数 = 离线结算 + 网络补结算（对外口径不变）。
        return offline_settled + net_settled

    def _settle_by_history(self, store=None) -> int:
        """按**已采集到的开奖结果**直接判定输赢，不依赖站点评分。

        原理：每帖 tid 的开奖结果（``roll`` → ``play``）是插件自己从板块列表
        解析后落盘的，一帖就是一期，结果一旦产生不会再变。所以「押什么、开了
        什么」可以直接比出来：命中按站点官方赔率（``dice.PAYOUT``，含本金口径）
        给净收益，未命中就是亏掉本金。

        这条路径不发任何网络请求，因此也覆盖早先被 ``settle_give_up`` 标记
        放弃网络轮询的积压注——否则它们会永远停在「待开奖」，战绩永远为 0。

        Args:
            store: 账本。

        Returns:
            本次结算的笔数。
        """
        if store is None:
            return 0
        drawn = self._drawn_map(store)
        if not drawn:
            return 0
        # 同 tid 的开奖时间映射，用于安全校验：真机上偶有「远古同名 tid」——
        # 若某条历史记录带开奖时间且**早于**本注的下注时间，它绝不可能是本注的
        # 结果，必须跳过，否则会把一笔新注错判成败、污染账目。
        drawn_at = self._drawn_time_map(store)
        # 老账里可能存的是中文玩法（「豹子」「顺子」），统一成 dice 的键再比。
        alias = {"豹子": dice.BAOZI, "顺子": dice.SHUNZI, "大": "da", "小": "xiao"}
        settled = 0
        for item in store.pending_settle(include_give_up=True):
            tid = int(item.get("tid") or 0)
            if tid <= 0:
                continue
            actual = drawn.get(tid)
            if actual is None:
                # 这一期开奖结果还没采到，留给帖子评分路径/下一轮。
                continue
            # 安全校验：历史开奖时间若明确早于下注时间，说明这是远古同名 tid，
            # 不是本注的结果，跳过（不落任何账，留给按时间匹配路径处理）。
            bet_ts = self._parse_ts_local(item.get("bet_at"))
            draw_ts = drawn_at.get(tid)
            if bet_ts is not None and draw_ts is not None and draw_ts < bet_ts:
                self._log(
                    "debug",
                    f"帖子 {tid} 的历史开奖时间早于下注时间，疑似远古同名 tid，跳过",
                )
                continue
            play = str(item.get("play") or "").strip()
            play = alias.get(play, play)
            amount = int(item.get("bet") or 0)
            if play not in dice.PAYOUT or amount <= 0:
                continue
            if play == actual:
                net = int(round(amount * (dice.PAYOUT[play] - 1.0)))
                result = "win"
            else:
                net = -amount
                result = "lose"
            # 用这笔注的下注时间归属周期：补齐积压注时若一律记成「此刻」，
            # 几天前的输赢会全堆到今天（出现「今日 14 笔却亏 2.9 万」）。
            store.record_settle(tid, result, net, when=item.get("bet_at"))
            settled += 1
            self._log(
                "info",
                f"帖子 {tid} 已按开奖结果结算：押 {play} 开 {actual} → "
                f"{'赢' if result == 'win' else '输'} {net:+d} 魔力",
            )
            if result == "win":
                self._notify_win(item, net, store=store)
        if settled:
            self._log("info", f"按开奖结果结算 {settled} 笔")
        return settled

    def _forumid_of(self, item: Dict[str, Any]) -> int:
        """取一条帖子记录里落盘的 ``forumid``；没有则退回第一个配置板块。

        多板块配置下，结算 / 补抓要把请求发往帖子**真实所属**的板块，
        否则 URL 里的 ``fid`` 与帖子板块不符，站点按板块过滤会返回空页。
        """
        try:
            fid = int((item or {}).get("forumid") or 0)
        except (TypeError, ValueError):
            fid = 0
        if fid <= 0:
            fid = int(self._forumids[0]) if self._forumids else 0
        return fid

    @staticmethod
    def _drawn_map(store) -> dict[int, str]:
        """``tid -> 开奖玩法`` 的映射，取自已落盘的开奖历史。"""
        try:
            history = store.history()
        except Exception:
            return {}
        drawn: dict[int, str] = {}
        for rec in history or []:
            try:
                tid = int(rec.get("tid") or 0)
            except (TypeError, ValueError):
                continue
            play = str(rec.get("play") or "")
            if tid > 0 and play:
                drawn[tid] = play
        return drawn

    @classmethod
    def _drawn_time_map(cls, store) -> dict[int, datetime]:
        """``tid -> 开奖时间`` 的映射（只收明确带开奖时间的记录）。

        用于 ``_settle_by_history`` 的安全校验：只有当某 tid 的开奖时间明确落在
        本注下注时间之后，才认定它是本注的结果。没有开奖时间的记录不进映射，
        因此不影响仅凭 tid 命中的历史数据。
        """
        try:
            history = store.history()
        except Exception:
            return {}
        out: dict[int, datetime] = {}
        for rec in history or []:
            try:
                tid = int(rec.get("tid") or 0)
            except (TypeError, ValueError):
                continue
            if tid <= 0:
                continue
            ts = cls._parse_ts_local(rec.get("at") or rec.get("time"))
            if ts is not None:
                out[tid] = ts
        return out

    @staticmethod
    def _parse_ts_local(value: Any) -> datetime | None:
        """宽松解析时间戳：兼容 ``2026-12-07 13:01:31`` 与 ISO 带时区两种写法。"""
        s = str(value or "").strip().replace("T", " ")
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except (ValueError, TypeError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CN_TZ)
        return dt

    def _settle_by_time(self, store=None, max_wait_minutes: int = 45) -> int:
        """按「下注时间之后的下一次开奖」结算。

        为什么必须有这条路径：真机诊断显示，下注帖的 tid 与开奖结果的 tid
        **不是同一套编号**——68 笔待结算全部落在历史 tid 区间内，却 0 笔能按
        tid 命中。按 tid 匹配因此永远结算不了。

        而时间轴是连续可靠的：每笔注都押在「当前待开奖那一轮」，它之后的
        下一次开奖就是这注的结果。这里以 ``bet_at`` 为锚，取之后最近、且在
        等待上限之内的那次开奖。

        **不设「一次开奖只能配一笔注」的限制**：同一轮里若下了两笔，它们本就
        该对应同一次开奖；而一旦按「占用/未占用」去抢，密集下注时靠后的注会被
        前面的注把候选开奖抢光，永远配不上（0.2.33 实测就残留十几笔长挂）。

        Args:
            store: 账本。
            max_wait_minutes: 允许的最大等待分钟数（开奖间隔约 10 分钟）。

        Returns:
            本次结算笔数。
        """
        if store is None:
            return 0
        try:
            history = store.history()
        except Exception:
            return 0
        draws: list[tuple[datetime, str]] = []
        for rec in history or []:
            at = self._parse_ts_local(rec.get("at") or rec.get("time"))
            play = str(rec.get("play") or "").strip()
            # 每一次开奖都是候选：开了 other（既非顺子也非豹子）就说明这注输了。
            # 旧写法只收 shunzi/baozi，等于要「等到下一次真开顺/豹」才认结果——
            # 而顺/豹合计只占约 14%，中间常隔几小时，绝大多数注会因超过等待上限
            # 而永远配不上，症状就是「几十笔永远待开奖」。
            if at is not None and play:
                draws.append((at, play))
        # 注意：这里**不能**因为 draws 为空就直接返回——历史为空时仍然要对「账龄
        # 超过 24 小时」的注做「无法结算」标记，否则页面上的待开奖数会永远挂着。
        draws.sort(key=lambda x: x[0])
        alias = {"豹子": dice.BAOZI, "顺子": dice.SHUNZI}
        try:
            pending = store.pending_settle(include_give_up=True)
        except Exception:
            return 0
        far = datetime.max.replace(tzinfo=_CN_TZ)

        def _bet_ts(item: dict) -> datetime:
            return self._parse_ts_local(item.get("bet_at")) or far

        settled = 0
        voided = 0
        now = datetime.now(_CN_TZ)
        for item in sorted(pending, key=_bet_ts):
            bet_at = self._parse_ts_local(item.get("bet_at"))
            if bet_at is None:
                continue
            tid = int(item.get("tid") or 0)
            raw_play = str(item.get("play") or "").strip()
            play = alias.get(raw_play, raw_play)
            amount = int(item.get("bet") or 0)
            if play not in dice.PAYOUT or amount <= 0:
                continue
            match: tuple[int, str] | None = None
            for idx, (at, actual) in enumerate(draws):
                if at <= bet_at:
                    continue
                if (at - bet_at).total_seconds() > max_wait_minutes * 60:
                    break
                match = (idx, actual)
                break
            if match is None:
                # 账龄超过 24 小时还找不到对应开奖：那段时间的历史有缺口（插件停盘
                # 或站点抽风时没采集到开奖），这笔注永远等不到结果。标成「无法结算」
                # 从待开奖里摘出来，否则页面的待开奖数永远清不掉，看着像又出 bug。
                age_hours = (now - bet_at).total_seconds() / 3600.0
                if age_hours >= 24.0 and store.record_settle_void(
                    tid, "超过 24 小时没有对应开奖记录（那段时间未采集到开奖）"
                ):
                    voided += 1
                continue
            idx, actual = match
            if play == actual:
                net = int(round(amount * (dice.PAYOUT[play] - 1.0)))
                result = "win"
            else:
                net = -amount
                result = "lose"
            # 归属到**开奖时间**，这样补结算旧注时今日/本周的数字仍然对得上账。
            store.record_settle(tid, result, net, when=draws[idx][0].isoformat())
            settled += 1
            self._log(
                "info",
                f"帖子 {tid} 按时间匹配结算：押 {play} 开 {actual} @ "
                f"{at:%m-%d %H:%M} → {'赢' if result == 'win' else '输'} {net:+d}",
            )
            if result == "win":
                self._notify_win(item, net, store=store)
        if settled:
            self._log("info", f"按时间匹配结算 {settled} 笔")
        if voided:
            self._log(
                "warning",
                f"{voided} 笔下注超过 24 小时没有对应开奖记录，已标为无法结算",
            )
        return settled

    def _settle_offline(self, store=None) -> int:
        """离线结算总入口：先按 tid 精确匹配，再按时间就近匹配。"""
        if store is None:
            return 0
        settled = self._settle_by_history(store) + self._settle_by_time(store)
        # 把历史流水的结算时间戳修正到「下注/开奖那天」（幂等，已修正的会跳过），
        # 否则补齐积压注时今日/本周的盈亏会被几天的旧账一次性灌爆。
        try:
            fixed = store.restamp_settle_ledger()
        except Exception:
            fixed = 0
        if fixed:
            self._log("info", f"修正 {fixed} 条结算流水的归属时间")
        if settled or fixed:
            try:
                store.save()
            except Exception:
                pass
        return settled

    def _log_settle_probe(self, tid: int, raw: str, bet_text: str) -> None:
        """结算匹配不上时，每个帖子每进程只打一次探针，避免刷屏。"""
        label = f"结算探针 {tid}"
        try:
            if label in self._probed:
                return
            self._probed.add(label)
        except Exception:
            return
        try:
            self._log("info", f"[站点探针] {label}｜" + parsers.settle_probe_hint(raw, bet_text))
        except Exception:
            pass

    def _scan_thread(
        self,
        tid: int,
        out: Dict[str, Any],
        store=None,
        client=None,
        forumid: Optional[int] = None,
    ) -> None:
        """详情页解析：formhash、骰子、结算。解析失败只记错误，不猜值。

        ``forumid`` 为帖子真实所属板块，抓详情时透传给 client，保证 URL 里的
        ``fid`` 与该帖板块一致；缺省（None）时退回第一个配置板块以兼容旧调用。
        """
        store = store if store is not None else self._store
        client = client if client is not None else self._client
        if store is None or client is None:
            return
        fid = int(forumid) if forumid is not None else int(self._forumids[0])
        try:
            raw = client.fetch_thread(tid, forumid=fid)
        except (AuthError, QuotaExceeded):
            raise
        except Exception as exc:
            store.record_error(f"详情页抓取失败 tid={tid}: {exc}")
            self._log("warning", f"帖子 {tid} 抓取失败：{exc}")
            return

        formhash = find_formhash(raw)
        if formhash:
            self._formhash_cache[tid] = formhash
            # 0 号键存「本会话用过的任意一个 formhash」，帖子页没有表单时直接复用
            self._formhash_cache[0] = formhash

        # 只有「已下注待结算」的帖子才谈结算，且只认自己那一楼的评分。
        if store.thread_status(tid) == ST_SUBMITTED:
            thread = store.get_thread(tid) or {}
            bet_text = str(thread.get("bet_text") or "").strip()
            if not bet_text:
                play = str(thread.get("play") or "").strip()
                amount = int(thread.get("bet") or 0)
                bet_text = f"{play} {amount}".strip() if play else ""
            settle = parsers.extract_settle_for_bet(
                raw,
                bet_text,
                self._settle_pattern,
                username=str((store.profile() or {}).get("username") or ""),
            )
            if settle is not None:
                store.record_settle(tid, settle[0], settle[1])
                out["settled"] = int(out.get("settled") or 0) + 1

        try:
            roll = parsers.extract_roll(raw, self._dice_pattern)
        except parsers.ParseError as exc:
            # 未开奖的帖子（标题只有时间、还没有【】结果）不是错误，别标记失败：
            # 标记成 ST_FAILED 会让它在开奖后永久不再被抓，反而漏掉这一局。
            if parsers.looks_pending(raw):
                self._log("debug", f"帖子 {tid} 尚未开奖，保留待下轮再抓")
                # 尚未开奖 = 正在接受下注，是本轮唯一合法的回帖目标。
                draw_at = parsers.extract_draw_time(raw) or _fmt_dt(_now())
                out["bet_targets"].append((draw_at, tid, fid))
                return
            # 真·解析失败（页面有【】但格式对不上）：用 ST_FAILED 暴露出来。
            store.upsert_thread(
                tid, status=ST_FAILED, parse_error=str(exc)[:200], forumid=fid
            )
            store.record_error(f"骰子解析失败 tid={tid}: {exc}")
            self._log("warning", f"帖子 {tid} 骰子解析失败：{exc}")
            return

        play = dice.classify(roll)
        # 用标题里的真实开奖时间，抽不到才退化为抓取时间——别再拿抓取时间冒充开奖时间
        draw_at = parsers.extract_draw_time(raw) or _fmt_dt(_now())
        if store.add_history(tid, roll, play, at=draw_at):
            out["new_records"] = int(out.get("new_records") or 0) + 1
        if store.thread_status(tid) in (None, ST_SEEN):
            store.upsert_thread(
                tid, status=ST_PARSED, roll=list(roll), play=play, forumid=fid
            )

    def _run_round(self, trigger: str = "manual") -> Dict[str, Any]:
        """一轮完整流程。可被 cron / API / 命令调用，互斥且可重复进入。"""
        out: Dict[str, Any] = {
            "trigger": trigger,
            "started_at": _fmt_dt(_now()),
            "scanned": 0,
            "new_records": 0,
            "settled": 0,
            "action": strategy.ACTION_SKIP,
            "bets": [],
            "notice": "",
            # (draw_at, tid)，本轮扫到的「尚未开奖、可回复」的帖子
            "bet_targets": [],
            # 列表页顺序（最新帖在前）的前几个 tid，下注兜底用
            "recent_tids": [],
        }
        with self._lock:
            if self._running:
                # 不调用 _finish：否则会覆盖正在执行那一轮的 _last_result/_last_error
                # 关键：开奖窗口内的定时轮次撞上长轮次（bootstrap）时不能丢，
                # 登记补跑，等当前轮结束由 finally 立刻补一轮。
                # catchup/bootstrap 自己被挡时不重复登记，避免连环补跑
                if trigger not in ("catchup", "bootstrap"):
                    self._catchup_pending = True
                    self._log("info", "上一轮尚未结束，已登记补跑（开奖不漏抓）")
                else:
                    self._log("info", "上一轮尚未结束，本轮跳过")
                return {
                    "trigger": trigger,
                    "started_at": out["started_at"],
                    "ok": False,
                    "message": "上一轮尚未结束，本轮跳过（已登记补跑）"
                    if self._catchup_pending else "上一轮尚未结束，本轮跳过",
                    "scanned": 0,
                    "new_records": 0,
                    "settled": 0,
                }
            self._running = True
            if trigger == "catchup":
                # 只有补跑真正拿到锁才消费登记标志；被挡时保留，下一次继续补
                self._catchup_pending = False
            # 整轮持有快照：并发保存配置/停止插件会把 self._store 置空，
            # 用局部量就不会中途踩空（曾触发 'NoneType' has no attribute 'thread_status'）。
            store = self._store
            client = self._client

        try:
            if not self._enabled:
                return self._finish(out, False, "插件未启用")
            if store is None or client is None:
                return self._finish(out, False, "数据或网络客户端未初始化，请重新保存配置")

            if store.roll_day():
                self._log("info", "跨日：当日统计已重置")
                if client.daily_count:
                    client.reset_daily()

            # 用今日流水重算 day 块：清掉 0.2.38 之前「补结算往日旧账写进今日」
            # 留下的污染值（否则今日盈亏会显示成几万、并把止损误顶爆）。
            try:
                store.sync_day_from_ledger()
            except Exception as exc:
                self._log("warning", f"同步今日统计失败：{exc}")

            # 自愈：旧版「连续失败」触发的停盘是持久化的，且旧版跨日不清它。
            # 只要失败计数已归零（说明本轮起不再有新增失败），就自动解除这种
            # 软停盘——不用等跨日、也不用手动点 /resume。Cookie 失效/配额耗尽
            # 这类硬故障仍保留人工干预（下面单独判断）。
            if store.auto_recover_halt():
                self._log("info", "已自动解除「连续失败」停盘，恢复下注与结算")

            # 失败帖自愈：解析失败（ST_FAILED）的帖子若已超过 24 小时仍没成功，
            # 多半是当时站点返回了半截页/限流空页，被误判成永久失败。给个自愈
            # 窗口——重置为未处理，让后续轮次重新解析，避免开奖后漏抓整局。
            try:
                healed = store.reset_stale_failed(hours=24)
                if healed:
                    self._log(
                        "info",
                        f"失败帖自愈：{len(healed)} 条超过 24 小时的解析失败帖已重置重试",
                    )
            except Exception as exc:
                self._log("warning", f"失败帖自愈失败：{exc}")

            # 每轮**开头**先做一次「离线结算」：只读已采集的开奖结果，零网络请求。
            # 结算原先排在整轮末尾，而一轮扫描在站点限流下可能跑十几分钟，
            # 「待开奖」会长时间不变，装完新版本看起来像没生效。提到开头后，
            # 任何一轮启动（含定时/手动）都会先把已开奖的注结算掉。
            try:
                early = self._settle_offline(store)
                if early:
                    out["settled"] = int(out.get("settled") or 0) + early
            except Exception as exc:
                self._log("warning", f"离线结算失败：{exc}")

            # 先刷新用户名/魔力值（10 分钟内不重复抓），失败只跳过
            self._refresh_profile(store=store, client=client)

            # 风控拆分（关键修复）：不能再用「check_risk 不过就整轮结束」。
            #  - 硬停：停盘（Cookie 失效 / 配额耗尽）或当日请求数已用尽——继续
            #    扫描/结算只会失败或白耗额度，整轮结束。
            #  - 软风控：止损 / 止盈 / 下注次数上限 / 投入上限——**只停「下注」**，
            #    扫描采集开奖、结算必须照常。旧版对任何 check_risk 失败都 return，
            #    导致「止损一触发 → 整轮 skip → 连开奖都不采集、不结算」，历史卡
            #    在最后扫描时刻、待开奖永远清不掉（真机故障：数据停在 13:12）。
            # auto_recover_halt 已在上方清掉「连续失败」软停盘，此刻仍 halted 的
            # 只剩 Cookie 失效 / 配额耗尽这类硬故障。
            day_block = (store.summary() or {}).get("day") or {}
            bet_ok, bet_reason = store.check_risk(
                max_bets_per_day=self._max_bets_per_day,
                max_stake_per_day=self._max_stake_per_day,
                stop_loss=self._stop_loss,
                take_profit=self._take_profit,
                max_requests_per_day=self._max_requests_per_day,
            )
            hard_stop = bool(day_block.get("halted")) or (
                "请求数已达上限" in str(bet_reason)
            )
            if hard_stop:
                return self._finish(out, False, str(bet_reason) or "当日已停止")
            out["bet_allowed"] = bool(bet_ok)
            out["bet_block_reason"] = "" if bet_ok else str(bet_reason)
            if not bet_ok:
                # 不 return：继续扫描采开奖 + 结算，只是本轮不下注。
                self._log("info", f"本轮只采集与结算、不下注：{bet_reason}")

            fail_before = int(store.summary().get("consecutive_failures") or 0)
            out["settled"] = self._settle_pending(store=store, client=client)

            # ---- 样本策略：首次补齐后只做增量 ----
            # 首轮起每轮分批抓满 bootstrap_size 条历史开奖并落盘；
            # 抓满后列表页仍翻（很便宜），但详情页只给从未见过的 tid，
            # 已 parsed/settled/submitted 的老帖一律不再请求。
            have = len(store.history())
            bootstrapping = have < int(self._bootstrap_size)
            remaining = max(0, int(self._bootstrap_size) - have)
            per_round = max(0, int(self._max_threads_per_round))
            budget = min(per_round, remaining) if bootstrapping else per_round
            page_limit = max(int(self._max_pages), 20) if bootstrapping else int(self._max_pages)
            out["bootstrapping"] = bootstrapping
            out["sample_size"] = have

            if bootstrapping:
                # 首次补齐：把列表翻一遍攒成队列，之后只啃队列，不再每轮重翻列表。
                if not self._tids_backlog:
                    self._tids_backlog = self._discover_tids(page_limit, client=client)
                    self._log("info", f"样本补齐：列表发现 {len(self._tids_backlog)} 条待解析帖子")
                pairs = list(self._tids_backlog)
            else:
                pairs = self._discover_tids(page_limit, client=client)
            # pairs 是 [(tid, forumid), ...]，发现 TID 时已绑定其所属板块。
            # 列表页顺序是「最新帖在前」。留前几个给下注兜底：本轮预算若没扫到
            # 未开奖帖，就靠它们再确认一次，否则会出现「有建议却没地方回帖」。
            out["recent_tids"] = pairs[:5]
            # 只扫从未见过的 tid；同时保留每个 tid 对应的 forumid，逐帖动态传参。
            fresh = [(tid, fid) for tid, fid in pairs if store.thread_status(tid) is None]
            # 顺序随机，降低被识别为固定脚本的概率；限速由客户端 Throttle 负责
            random.shuffle(fresh)
            out["scanned"] = len(fresh)
            req_limit = int(self._max_requests_per_day)
            for tid, fid in fresh[:budget]:
                if self._stop_event.is_set():
                    self._log("info", "收到停止信号，本轮扫描提前结束")
                    break
                # 0 表示不限；只有 >0 时才按配额截止（原写法 max(1,0)=1 会把"不限"变成只跑一条）
                if req_limit > 0 and client.daily_count >= req_limit:
                    self._log("warning", "当日请求配额已用尽，提前结束本轮扫描")
                    break
                self._scan_thread(tid, out, store=store, client=client, forumid=fid)
                # 失败即停：连续失败达到阈值立刻终止本轮，不再继续消耗配额与请求。
                # 之前只在循环结束后判断，会先打满 budget 次失败请求才停，白白浪费一整天额度。
                if int(store.summary().get("consecutive_failures") or 0) >= max(
                    1, int(self._failure_limit)
                ):
                    self._log("warning", "连续失败达到上限，提前终止本轮扫描")
                    break
            if bootstrapping:
                # 只保留仍未解析的 (tid, forumid)；已 parsed/failed 的从队列里剔掉，下轮直接啃剩余。
                self._tids_backlog = [
                    (t, fid)
                    for (t, fid) in self._tids_backlog
                    if store.thread_status(t) is None
                ]
            out["sample_size"] = len(store.history())
            if bootstrapping:
                self._log(
                    "info",
                    f"样本补齐中：{out['sample_size']}/{self._bootstrap_size} 条，"
                    f"本轮新增 {out['new_records']} 条",
                )

            result = strategy.suggest(
                store.history(),
                window=self._window,
                enabled_plays=self._plays,
                miss_threshold=self._miss_threshold,
                min_bet=self._min_bet,
                max_bet=self._max_bet,
                min_sample=self._min_sample,
            )
            out["action"] = result.get("action")
            out["suggestion"] = {
                "play": result.get("play"),
                "play_name": result.get("play_name"),
                "amount": result.get("amount"),
                "expected_net": result.get("expected_net"),
                "reason": result.get("reason"),
            }
            notice = strategy.format_notice(result)
            out["notice"] = notice
            # 默认（important）不推每轮建议：同样的句式一天几十条，只会被划走。
            # 想逐轮看建议就把「通知范围」改成「每轮都推建议」。
            out["notice_pushed"] = False
            if self._notify and self._notify_scope == NOTIFY_SCOPE_ALL:
                out["notice_pushed"] = self._push_notice("逮顺捉豹", notice)

            if result.get("action") == strategy.ACTION_BET:
                can_bet, why = self._can_bet()
                if not can_bet:
                    self._log("info", f"本轮只提示不下注：{why}")
                else:
                    # 下注目标：本轮发现的「尚未开奖、正在接受下注」的帖子，
                    # 取开奖时间最近（最新）的那一帖。绝不能回复已开奖的历史帖。
                    targets = out.get("bet_targets") or []
                    # (draw_at, tid, forumid) 按开奖时间字符串排序，取最新 → (tid, forumid)
                    if targets:
                        _, scan_target, scan_fid = sorted(targets, key=lambda x: x[0])[-1]
                    else:
                        scan_target, scan_fid = 0, 0
                    # **现抓列表**优先：本轮扫描用的页面可能已经过期，帖子早已被锁定。
                    # _pick_open_target 遍历所有板块返回 (tid, forumid)。
                    target, target_fid = self._pick_open_target(client)
                    if not target:
                        target, target_fid = scan_target, scan_fid
                    if not target:
                        # 兜底：本轮预算是随机顺序扫的，很可能整轮都没碰到那条
                        # 正在接受下注的新帖。按列表页顺序（最新在前）再确认几条，
                        # 别让「有建议」和「能下注」因为抽样而错开。
                        target, target_fid = self._find_pending_target(
                            out.get("recent_tids") or [], client
                        )
                    if target and store.is_settled_or_submitted(int(target)):
                        # 同一帖只下一次：一帖 = 一期开奖。18:10 已回帖、18:14 又
                        # 抓列表发现它还没开奖，再发一次就是同一期重复押注，白烧
                        # 魔力还可能被判灌水。账本里已有这笔就跳过。
                        self._log("info", f"帖子 {target} 已下过注（等待开奖），本轮不重复回复")
                        target = 0
                    if not target:
                        self._log(
                            "warning",
                            "有建议但本轮没有尚未开奖的帖子可回复，本轮不参与",
                        )
                    else:
                        ok2, reason2 = store.check_risk(
                            max_bets_per_day=self._max_bets_per_day,
                            max_stake_per_day=self._max_stake_per_day,
                            stop_loss=self._stop_loss,
                            take_profit=self._take_profit,
                            max_requests_per_day=self._max_requests_per_day,
                        )
                        if not ok2:
                            self._log("warning", f"下注前风控拦截：{reason2}")
                        else:
                            bet_text = str(result.get("bet_text") or "")
                            # forumid 映射：从 recent_tids 的 (tid, forumid) 里查每个候选帖的板块。
                            fid_by_tid: Dict[int, int] = {}
                            for entry in out.get("recent_tids") or []:
                                if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                                    try:
                                        fid_by_tid[int(entry[0])] = int(entry[1])
                                    except (TypeError, ValueError):
                                        continue
                            fid_by_tid[int(target)] = int(target_fid)
                            # 目标帖随时可能到点被自动锁定（站点开奖即锁帖）。
                            # 被锁就换**列表里真实存在的骰子帖**重试，最多顺延两次。
                            # 不能盲目用 tid+1：2026-12-05 日志里 86303 被锁后顺延到
                            # 86304，而 86304 是普通主题帖，差点往无关帖子里回「豹子 813」。
                            dice_tids = sorted(
                                {
                                    int(entry[0] if isinstance(entry, (tuple, list)) else entry)
                                    for entry in (out.get("recent_tids") or [])
                                    if int(entry[0] if isinstance(entry, (tuple, list)) else entry)
                                    >= int(target)
                                }
                            )
                            candidates = [int(target)]
                            for extra in dice_tids:
                                if extra != int(target) and len(candidates) < 3:
                                    candidates.append(extra)
                            # 回帖：按候选顺序尝试；遇「锁定/无权」自动标记该帖并换下一个。
                            # 这一层把「换帖」与「不误记失败」都收进 _reply_bet_with_fallback，
                            # 主流程只管结果：成功就记账、失败是「无开放帖」就不算故障。
                            (
                                sent,
                                target,
                                target_fid,
                                last_verdict,
                                only_unavailable,
                            ) = self._reply_bet_with_fallback(
                                bet_text,
                                int(target),
                                int(target_fid),
                                candidates,
                                fid_by_tid,
                                store,
                                client,
                            )
                            if not sent:
                                if only_unavailable:
                                    # 所有候选帖都「锁定/无权」= 本轮已无开放帖可下注。
                                    # 这不是故障，绝不记为失败（否则会被拉去停盘）。
                                    self._log(
                                        "info",
                                        f"本轮无开放帖可回（候选均锁定/无权），本轮不参与：{last_verdict}",
                                    )
                                else:
                                    # **绝不**把被拒的回帖记成已下注：记了就会让
                                    # 面板盈亏和站点真实流水对不上。
                                    store.record_error(
                                        f"回帖被拒 tid={target}：{last_verdict}"
                                    )
                            else:
                                # 回帖成功之后才记账，失败绝不记成已下注。
                                # 记上 forumid，供后续结算按帖子真实所属板块抓详情。
                                # 顺手清掉此前「回帖被拒·主题已被锁定」这类已恢复的旧错误。
                                store.clear_error()
                                store.record_bet(
                                    target,
                                    str(result.get("play") or ""),
                                    int(result.get("amount") or 0),
                                    bet_text=bet_text,
                                )
                                store.upsert_thread(target, forumid=int(target_fid))
                                out["bets"].append(
                                    {
                                        "tid": target,
                                        "play": result.get("play"),
                                        "amount": result.get("amount"),
                                    }
                                )
                                self._log(
                                    "info",
                                    f"已回帖下注：帖子 {target}（板块 {target_fid}），{bet_text}",
                                )
                                if self._mark_notice_read:
                                    self._mark_read_best_effort(
                                        self._formhash_cache.get(int(target))
                                        or self._formhash_cache.get(0)
                                        or "",
                                        store=store,
                                        client=client,
                                    )

            fail_after = int(store.summary().get("consecutive_failures") or 0)
            if fail_after > fail_before and fail_after >= max(1, int(self._failure_limit)):
                reason_fail = f"连续失败 {fail_after} 次，已停止当日任务"
                store.halt_day(reason_fail)
                return self._finish(out, False, reason_fail)
            if fail_after <= fail_before:
                # 仅当本轮无新增失败才清零；否则"每轮清零"会让 failure_limit 永远触发不了
                store.reset_failures()
            store.touch_run()
            return self._finish(out, True, "本轮完成")
        except AuthError as exc:
            store.record_error(f"Cookie 失效：{exc}")
            store.halt_day("站点 Cookie 失效，需重新登录")
            return self._finish(out, False, f"Cookie 失效：{exc}")
        except QuotaExceeded as exc:
            store.halt_day("当日请求配额已用尽")
            return self._finish(out, False, f"请求配额已用尽：{exc}")
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            # store 可能在本轮进行中被并发保存配置置空（self._store 已被快照到局部量，
            # 但局部量本身也可能在异常发生前就被外部改成 None），调用前必须判空。
            if store is not None:
                try:
                    store.record_error(message)
                except Exception:
                    pass
            self._log("error", f"轮次异常：{message}\n{traceback.format_exc()[-800:]}")
            try:
                failures = int(store.summary().get("consecutive_failures") or 0)
                if failures >= max(1, int(self._failure_limit)):
                    store.halt_day(f"连续失败 {failures} 次，自动停止当日任务")
            except Exception:
                pass
            return self._finish(out, False, message)
        finally:
            with self._lock:
                self._running = False
                need_catchup = bool(self._catchup_pending)
            if store is not None:
                try:
                    store.save()
                except Exception as exc:
                    self._log("warning", f"轮次落盘失败：{exc}")
            # 当前长轮次刚释放锁，立刻补跑一轮实时采集。
            # 补跑轮次的 trigger 是 catchup，它自己被挡时不会再登记，避免连环补跑。
            if need_catchup and not self._stop_event.is_set() and self._enabled:
                self._kick_catchup()

    def _kick_catchup(self) -> None:
        """起一轮补跑；已有补跑线程在跑就不重复起。"""
        with self._lock:
            if self._catchup_thread is not None and self._catchup_thread.is_alive():
                return
            try:
                self._catchup_thread = threading.Thread(
                    target=self._run_round,
                    kwargs={"trigger": "catchup"},
                    name="sbzbjz-catchup",
                    daemon=True,
                )
                self._catchup_thread.start()
            except Exception as exc:
                self._log("warning", f"启动补跑失败：{exc}")

    def _mark_read_best_effort(self, formhash: str = "", store=None, client=None) -> None:
        """标记已读是清洁工作，失败只记 debug，绝不影响主流程。"""
        store = store if store is not None else self._store
        client = client if client is not None else self._client
        if store is None or client is None:
            return
        try:
            client.mark_notice_read(formhash=formhash)
        except Exception as exc:
            self._log("debug", f"标记已读跳过：{exc}")

    def _notify_win(self, item: Dict[str, Any], amount: int, store=None) -> bool:
        """中奖通知：一条讲清「哪一注、赢多少、今天总账」。

        只在结算结果为 ``win`` 时由 :meth:`_settle_pending` 调用；
        输掉的局一律不推——中奖要报，输钱不用每局提醒一遍。
        """
        if not self._notify:
            return False
        play = str((item or {}).get("play") or "")
        play_name = strategy.PLAY_NAMES.get(play, play or "未知玩法")
        bet = int((item or {}).get("bet") or 0)
        tid = int((item or {}).get("tid") or 0)
        lines = [f"【逮顺捉豹】中奖 +{int(amount)} 魔力"]
        lines.append(f"帖子 {tid}：{play_name} {bet} 命中" if tid else f"{play_name} {bet} 命中")
        try:
            if store is not None:
                day = store.summary().get("day") or {}
                lines.append(
                    "今日 {wins} 中 / {losses} 负，净 {profit:+d} 魔力".format(
                        wins=int(day.get("wins") or 0),
                        losses=int(day.get("losses") or 0),
                        profit=int(day.get("profit") or 0),
                    )
                )
        except Exception as exc:
            self._log("debug", f"中奖通知取今日战绩失败：{exc}")
        self._log("info", f"中奖推送：{play_name} {bet} +{int(amount)}")
        return self._push_notice("逮顺捉豹 · 中奖", "\n".join(lines))

    def _notify_error(self, message: str) -> bool:
        """出错通知：同一句文案 ``ERROR_NOTICE_INTERVAL`` 秒内只推一次。

        站点抽风时一轮接一轮地失败，每轮都推就等于刷屏；这里按文案去重，
        同一类错误半小时只提醒一次，换了错误（例如从 502 变成 Cookie 失效）会立刻再推。
        """
        if not self._notify or not message:
            return False
        text = str(message).strip()
        if not text:
            return False
        now = time.monotonic()
        last_text, last_at = getattr(self, "_error_notice_state", ("", 0.0))
        if text == last_text and (now - last_at) < ERROR_NOTICE_INTERVAL:
            self._log("debug", "同类错误已提示过，本轮不重复推送")
            return False
        self._error_notice_state = (text, now)
        return self._push_notice("逮顺捉豹 · 出错", f"本轮没跑成功：{text}")

    def _push_notice(self, title: str, text: str) -> bool:
        """通过宿主消息通道推送。宿主没提供通道时只写日志。"""
        poster = getattr(self, "post_message", None)
        if not callable(poster):
            self._log("warning", "宿主未提供 post_message，通知已跳过")
            return False
        try:
            try:
                from app.schemas.types import NotificationType

                poster(mtype=NotificationType.Plugin, title=title, text=text)
            except (ImportError, AttributeError, TypeError):
                poster(title=title, text=text)
            return True
        except Exception as exc:
            self._log("warning", f"通知发送失败：{exc}")
            return False

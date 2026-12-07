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

import importlib
import inspect
import random
import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import dice, parsers, strategy
from .client import (
    AuthError,
    NetworkError,
    QuotaExceeded,
    ResponseError,
    SkyClient,
    compose_form_hint,
    find_formhash,
    formhash_hint,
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

__version__ = "0.2.39"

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
DEFAULT_DRAW_WINDOW = 12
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
        self._max_pages = 2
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
        # 样本补齐时缓存的待解析 tid 队列：翻页发现一次，跨轮次慢慢啃，
        # 避免每轮都重翻 20 页列表被限速拖到“一辈子凑不齐 250 条”。
        self._tids_backlog: List[int] = []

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

        self._max_pages = _as_int(cfg.get("max_pages"), 2, minimum=1)
        self._max_pages = min(self._max_pages, 10)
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

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """配置表单。每个 ``id`` 必须与 :meth:`_apply_config` 读取的 key 完全一致。"""
        try:
            threshold_text = ",".join(
                f"{key}:{self._miss_threshold.get(key, strategy.DEFAULT_MISS_THRESHOLD[key])}"
                for key in (dice.SHUNZI, dice.BAOZI)
            )
        except Exception:
            threshold_text = "顺子:8,豹子:35"
        try:
            site_options = self._site_options()
        except Exception:
            site_options = [
                {"title": self._site_name or "hdsky", "value": self._site_name or "hdsky"}
            ]
        form: List[dict] = [
            # ---- 总开关 ----
            {
                "id": "enabled",
                "title": "启用插件",
                "type": "switch",
                "default": self._enabled,
                "tooltip": "关闭后不再定时抓取，也不推送任何消息",
            },
            {
                "id": "run_after_save",
                "title": "保存后运行一次",
                "type": "switch",
                "default": self._run_after_save,
                "tooltip": "保存配置后立即在后台跑一轮，马上看到最新数据（样本未补齐时会自动补样本）",
            },
            {
                "id": "notify",
                "title": "发送通知",
                "type": "switch",
                "default": self._notify,
                "tooltip": "总开关。关闭后中奖与出错也不再推送",
            },
            {
                "id": "notify_scope",
                "title": "通知范围",
                "type": "select",
                "single": True,
                "default": self._notify_scope,
                "options": [
                    {"title": "仅中奖与出错（推荐）", "value": NOTIFY_SCOPE_IMPORTANT},
                    {"title": "每轮都推建议", "value": NOTIFY_SCOPE_ALL},
                ],
                "tooltip": "默认只在中奖、出错时各推一条；每轮的建议不推，避免几十条同样的话刷屏",
            },
            {
                "id": "only_notify",
                "title": "只提示不下注",
                "type": "switch",
                "default": self._only_notify,
                "tooltip": "已废弃，保留仅兼容旧配置。现在建议即下注，不再区分只提示/下注",
            },
            {
                "id": "auto_bet",
                "title": "允许自动下注",
                "type": "switch",
                "default": self._auto_bet,
                "tooltip": f"已废弃，保留仅兼容旧配置。{strategy.MARKET_BAN_NOTE}",
            },
            {
                "id": "dry_run",
                "title": "演练模式",
                "type": "switch",
                "default": self._dry_run,
                "tooltip": "已废弃，保留仅兼容旧配置。现在建议即下注，不再有空转演练",
            },
            {
                "id": "mark_notice_read",
                "title": "回帖后标记已读",
                "type": "switch",
                "default": self._mark_notice_read,
                "tooltip": "把已处理的帖子标为已读，减少重复扫到旧帖",
            },
            # ---- 站点 ----
            {
                "id": "site_name",
                "title": "站点（从站点管理选择）",
                "type": "select",
                "single": True,
                "default": self._site_name,
                "options": site_options,
                "tooltip": "直接选站点管理里已登录的站点即可，Cookie 自动读取，无需再手填域名",
            },
            {
                "id": "cookie",
                "title": "Cookie（可选 · 直接粘贴）",
                "type": "text",
                "default": self._cookie,
                "tooltip": "从站点管理读不到 Cookie 时才用：把浏览器里的整段 Cookie 粘进来覆盖",
            },
            {
                "id": "base_url",
                "title": "站点地址（可选）",
                "type": "text",
                "default": self._base_url,
                "placeholder": "留空自动按所选站点推导",
                "tooltip": "一般留空即可，会自动按所选站点推导；只有特殊域名才需手填，不含结尾斜杠",
            },
            {
                "id": "forumids",
                "title": "板块 ID",
                "type": "text",
                "default": ",".join(str(i) for i in self._forumids),
                "placeholder": "71",
                "tooltip": "多个用英文逗号分隔",
            },
            # ---- 解析规则（必须可配，不猜 DOM）----
            {
                "id": "thread_pattern",
                "title": "帖子链接正则",
                "type": "text",
                "default": self._thread_pattern,
                "tooltip": "从列表页提取 tid；写错会回退默认值并记错误日志",
            },
            {
                "id": "dice_pattern",
                "title": "骰子点数正则",
                "type": "text",
                "default": self._dice_pattern,
                "tooltip": "必须能抓到三个 1-6 的点数，抓不到就报解析失败",
            },
            {
                "id": "settle_pattern",
                "title": "结算结果正则",
                "type": "text",
                "default": self._settle_pattern,
                "tooltip": "抓输赢原文，用于统计真实盈亏",
            },
            # ---- 抓取节奏 ----
            {
                "id": "bootstrap_size",
                "title": "首次样本量",
                "type": "number",
                "default": self._bootstrap_size,
                "tooltip": (
                    "200-300。首次启动分批抓满这些历史开奖并落盘；"
                    "之后每轮只追加新增开奖，不再重复读历史"
                ),
            },
            {
                "id": "max_pages",
                "title": "列表页最多翻页",
                "type": "number",
                "default": self._max_pages,
                "tooltip": "上限 10，越大越容易被风控",
            },
            {
                "id": "max_threads_per_round",
                "title": "每轮最多抓详情页",
                "type": "number",
                "default": self._max_threads_per_round,
                "tooltip": "上限 200。按 10-30 秒间隔算，20 条约需 3-10 分钟",
            },
            {
                "id": "max_requests_per_day",
                "title": "每日请求上限",
                "type": "number",
                "default": self._max_requests_per_day,
                "tooltip": "0 表示不限。达到上限当日停止",
            },
            {
                "id": "min_interval",
                "title": "最小请求间隔（秒）",
                "type": "number",
                "default": self._min_interval,
                "tooltip": "不得小于 3 秒",
            },
            {
                "id": "max_interval",
                "title": "最大请求间隔（秒）",
                "type": "number",
                "default": self._max_interval,
                "tooltip": "实际间隔在最小与最大之间随机，且规避整分秒",
            },
            {
                "id": "timeout",
                "title": "请求超时（秒）",
                "type": "number",
                "default": self._timeout,
                "tooltip": "不得小于 5 秒",
            },
            {
                "id": "failure_limit",
                "title": "连续失败上限",
                "type": "number",
                "default": self._failure_limit,
                "tooltip": "连续解析或网络失败达到该值即当日停止，避免瞎跑",
            },
            # ---- 策略 ----
            {
                "id": "window",
                "title": "统计窗口（期）",
                "type": "number",
                "default": self._window,
                "tooltip": "只统计最近 N 期，不得小于 20",
            },
            {
                "id": "min_sample",
                "title": "出手最小样本（期）",
                "type": "number",
                "default": self._min_sample,
                "tooltip": "窗口内样本不足此值一律不出手，避免拿薄样本当信号；不得小于 20",
            },
            {
                "id": "plays",
                "title": "参与玩法",
                "type": "select",
                "default": list(self._plays),
                "options": [
                    {"title": "顺子", "value": dice.SHUNZI},
                    {"title": "豹子", "value": dice.BAOZI},
                ],
                "multiple": True,
                "tooltip": "两种玩法都是负期望，豹子返还率略高",
            },
            {
                "id": "miss_threshold",
                "title": "遗漏阈值",
                "type": "text",
                "default": threshold_text,
                "placeholder": "顺子:8,豹子:35",
                "tooltip": (
                    "连续遗漏达到阈值才出手；留空则按平均等待期推导（顺子 8、豹子 35）。"
                    "格式 玩法:期数，逗号分隔"
                ),
            },
            {
                "id": "min_bet",
                "title": "单注下限",
                "type": "number",
                "default": self._min_bet,
                "tooltip": "单位与站点一致",
            },
            {
                "id": "max_bet",
                "title": "单注上限",
                "type": "number",
                "default": self._max_bet,
                "tooltip": "小于下限时自动交换",
            },
            # ---- 风控（0 = 不限）----
            {
                "id": "max_bets_per_day",
                "title": "每日最多下注次数",
                "type": "number",
                "default": self._max_bets_per_day,
                "tooltip": "0 表示不限",
            },
            {
                "id": "max_stake_per_day",
                "title": "每日投入上限",
                "type": "number",
                "default": self._max_stake_per_day,
                "tooltip": "0 表示不限",
            },
            {
                "id": "stop_loss",
                "title": "止损（当日亏损）",
                "type": "number",
                "default": self._stop_loss,
                "tooltip": "0 表示不启用。触发后当日停止，次日恢复",
            },
            {
                "id": "take_profit",
                "title": "止盈（当日盈利）",
                "type": "number",
                "default": self._take_profit,
                "tooltip": "0 表示不启用。触发后当日停止，次日恢复",
            },
            # ---- 调度 ----
            {
                "id": "poll_minutes",
                "title": "轮询间隔（分钟）",
                "type": "number",
                "default": self._poll_minutes,
                "tooltip": (
                    "每 N 分钟唤醒一次；只在下方开奖窗口内真正请求站点。"
                    "开奖并不是严格整点/半点，写死 */30 会扑空。"
                ),
            },
            {
                "id": "draw_window",
                "title": "开奖窗口（±分钟）",
                "type": "number",
                "default": self._draw_window,
                "tooltip": (
                    "围绕整点与半点前后各 N 分钟抓取。"
                    "默认 ±12 覆盖实测开奖 08:32/16:51/17:24/18:40/02:33/06:52。"
                ),
            },
            {
                "id": "cron",
                "title": "自定义 cron（高级）",
                "type": "text",
                "default": self._cron,
                "placeholder": "留空 = 使用上面的窗口调度",
                "tooltip": "留空即用窗口调度；填写后完全按此 5 段表达式执行，忽略上面两项",
            },
        ]

        default: Dict[str, Any] = {
            "enabled": self._enabled,
            "notify": self._notify,
            "notify_scope": self._notify_scope,
            "only_notify": self._only_notify,
            "auto_bet": self._auto_bet,
            "dry_run": self._dry_run,
            "mark_notice_read": self._mark_notice_read,
            "run_after_save": self._run_after_save,
            "site_name": self._site_name,
            "cookie": self._cookie,
            "base_url": self._base_url,
            "forumids": ",".join(str(i) for i in self._forumids),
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
            "plays": list(self._plays),
            "miss_threshold": threshold_text,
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
            return self._to_v3_form(form), default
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

    @staticmethod
    def _card(title: str, bodies: List[dict]) -> dict:
        """拼一张 Vuetify 卡片，避免页面代码里重复写组件骨架。"""
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mb-4"},
            "content": [
                {
                    "component": "VCardTitle",
                    "props": {"class": "text-subtitle-1"},
                    "text": title,
                }
            ]
            + list(bodies),
        }

    def get_page(self) -> List[dict]:
        """详情页面：账户（用户名/魔力值）+ 今日/本周/本月/年度战绩 +
        逐把开奖结果 + 命中统计 + 返还率对照。

        只展示已经落盘的事实与概率常识；`current_miss` 明确标注为
        「已经遗漏多少期」，不写成「还差多少期会出」。
        """
        import html as _html

        try:
            history = self._store.history() if self._store is not None else []
        except Exception:
            history = []
        try:
            summary = strategy.summarize(history, self._window)
            state = self._store.summary() if self._store is not None else {}
            profile = self._store.profile() if self._store is not None else {}
            periods = self._store.period_stats() if self._store is not None else {}
        except Exception as exc:
            self._log("warning", f"页面数据读取失败：{exc}")
            summary = strategy.summarize([], self._window)
            state, profile, periods = {}, {}, {}

        last = self._last_result or {}
        esc = _html.escape

        # 通用卡片样式：用 rgba，明暗主题都读得清，不写死背景色
        card_style = (
            "flex:1 1 150px;min-width:140px;padding:12px 14px;border-radius:12px;"
            "background:rgba(128,128,128,.12);border:1px solid rgba(128,128,128,.22)"
        )
        label_style = "font-size:12px;opacity:.72;margin-bottom:4px"
        value_style = "font-size:20px;font-weight:700;line-height:1.15"

        def money_color(v: int) -> str:
            # 中国习惯：盈利红、亏损绿、持平跟随主题色
            if v > 0:
                return "#e53935"
            if v < 0:
                return "#43a047"
            return "inherit"

        def kpi(label: str, block: dict) -> str:
            bets = int(block.get("bets") or 0)
            profit = int(block.get("profit") or 0)
            wins = int(block.get("wins") or 0)
            losses = int(block.get("losses") or 0)
            pending = int(block.get("pending") or 0)
            sign = "+" if profit >= 0 else ""
            # 「12 笔 / 盈亏 +0 / 赢 0 输 0」如果不说清还剩几笔没开奖，
            # 看起来就像凭空糊了一个 0 上去。待结算必须做成一眼可见的琥珀色 pill，
            # 而不是 11px、opacity:.65 的弱化小字（浅色主题下几乎看不见）。
            pending_html = (
                '<span style="display:inline-block;margin-left:8px;padding:1px 8px;'
                'border-radius:999px;font-size:11px;font-weight:600;'
                'background:rgba(255,152,0,.16);color:#ef6c00">'
                f"{pending} 笔待开奖</span>"
                if pending > 0
                else ""
            )
            tally = f"赢 {wins} · 输 {losses}"
            if pending > 0:
                tally += f" · 待开奖 {pending}"
            return (
                f'<div style="{card_style}">'
                f'<div style="{label_style}">{esc(label)}</div>'
                f'<div style="{value_style}">{bets}'
                f'<span style="font-size:12px;font-weight:400;opacity:.7"> 笔</span></div>'
                f'<div style="font-size:13px;margin-top:6px;color:{money_color(profit)}">'
                f'盈亏 {sign}{profit} 魔力{pending_html}</div>'
                f'<div style="font-size:11px;opacity:.6;margin-top:2px">{tally}</div>'
                f'</div>'
            )

        # ---- 账户卡（用户名 / 魔力值 / 状态）----
        username = str(profile.get("username") or "").strip() or "未获取（运行一次后显示）"
        magic_text = str(profile.get("magic_text") or "").strip()
        if not magic_text and profile.get("magic") is not None:
            magic_text = f"{float(profile['magic']):,.1f}"
        if not magic_text:
            magic_text = "未获取"
        status_text = "运行中" if (self._store is not None and self._enabled) else "未就绪"
        sample_now = int(len(history))
        account_html = (
            '<div style="display:flex;flex-wrap:wrap;gap:12px">'
            f'<div style="{card_style}"><div style="{label_style}">Sky 用户名</div>'
            f'<div style="{value_style}">{esc(username)}</div></div>'
            f'<div style="{card_style}"><div style="{label_style}">当前魔力值</div>'
            f'<div style="{value_style};color:#f0a020">{esc(magic_text)}</div></div>'
            f'<div style="{card_style}"><div style="{label_style}">运行状态</div>'
            f'<div style="{value_style}">{esc(status_text)}</div>'
            f'<div style="font-size:11px;opacity:.6;margin-top:4px">'
            f'样本 {sample_now} / {int(self._bootstrap_size)}</div></div>'
            '</div>'
        )

        # ---- 周期 KPI（今日/本周/本月/年度）----
        periods_html = (
            '<div style="display:flex;flex-wrap:wrap;gap:12px">'
            + kpi("今日", periods.get("today") or {})
            + kpi("本周", periods.get("week") or {})
            + kpi("本月", periods.get("month") or {})
            + kpi("年度", periods.get("year") or {})
            + "</div>"
        )

        # ---- 逐把开奖（骰子点数 + 顺子/豹子/大小标签）----
        _BADGE_COLORS = {
            "顺子": "#2196f3",
            "豹子": "#9c27b0",
            "大": "#e53935",
            "小": "#43a047",
        }

        def play_badge(roll) -> str:
            try:
                nums = [int(x) for x in roll]
                label = dice.label_of(nums)
            except Exception:
                label = "其他"
            color = _BADGE_COLORS.get(label, "#808080")
            return (
                f'<span style="display:inline-block;padding:0 6px;border-radius:6px;'
                f'font-size:11px;background:{color}1a;color:{color}">{label}</span>'
            )

        def dice_html(roll) -> str:
            try:
                nums = [int(x) for x in roll]
            except Exception:
                return esc(str(roll))
            return "".join(
                '<span style="display:inline-flex;align-items:center;justify-content:center;'
                'width:26px;height:26px;margin-right:4px;border-radius:6px;'
                f'background:rgba(128,128,128,.18);font-weight:600">{n}</span>'
                for n in nums
            )

        rows = []
        for rec in history[:15]:
            roll = rec.get("roll") or []
            at = str(rec.get("at") or rec.get("time") or "")
            rows.append(
                '<div style="display:flex;align-items:center;gap:10px;padding:6px 0;'
                'border-bottom:1px solid rgba(128,128,128,.15)">'
                f'<div style="min-width:132px;font-size:12px;opacity:.75">{esc(at)}</div>'
                f'<div>{dice_html(roll)}</div>'
                f'<div>{play_badge(roll)}</div>'
                f'<div style="margin-left:auto;font-size:12px;opacity:.6">'
                f'#{esc(str(rec.get("tid") or ""))}</div>'
                '</div>'
            )
        recent_html = "".join(rows) if rows else '<div style="opacity:.7">暂无开奖记录</div>'

        # ---- 统计表：表头与数据用同一份列定义，杜绝列数错位 ----
        # 截图曾出现「表头 7 列、数据 6 列」导致整行左移一位，
        # 根因是表头写死、数据行由 format 拼字符串，两处各自维护会漂移。
        _cell = "padding:4px 6px;text-align:right;white-space:nowrap"
        _cell0 = "padding:4px 6px;text-align:left;white-space:nowrap"
        _head = "padding:4px 6px;text-align:right;white-space:nowrap;opacity:.75;font-weight:500"
        _head0 = "padding:4px 6px;text-align:left;white-space:nowrap;opacity:.75;font-weight:500"

        def _table(headers: List[str], rows: List[List[Any]]) -> str:
            # 表头与数据共用同一套列定义，杜绝「表头 7 列、数据 6 列」的错位；
            # scope="col" 让读屏器知道这是列标题。
            head = "".join(
                f'<th scope="col" style="{_head0 if i == 0 else _head}">{esc(h)}</th>'
                for i, h in enumerate(headers)
            )
            # 窄屏（Vuetify 卡片常被压到 400px 左右）下 7 列表格会挤爆，
            # 外层 overflow-x:auto 让它变成横向滚动而不是换行错乱；偶行加淡底
            # 便于横向追行。
            body = "".join(
                (
                    '<tr style="background:rgba(128,128,128,.06)">'
                    if idx % 2
                    else "<tr>"
                )
                + "".join(
                    f'<td style="{_cell0 if i == 0 else _cell}">{esc(str(v))}</td>'
                    for i, v in enumerate(row)
                )
                + "</tr>"
                for idx, row in enumerate(rows)
            )
            return (
                '<div style="overflow-x:auto">'
                '<table style="width:100%;border-collapse:collapse;font-size:13px;'
                'table-layout:auto">'
                f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
                "</div>"
            )

        stat_headers = ["玩法", "样本", "命中", "实际命中率", "理论概率", "当前遗漏", "最大遗漏"]
        stat_rows_data: List[List[Any]] = []
        for key in (dice.SHUNZI, dice.BAOZI):
            row = (summary.get("stats") or {}).get(key) or {}
            stat_rows_data.append([
                row.get("name") or "",
                int(row.get("total") or 0),
                int(row.get("hits") or 0),
                f'{float(row.get("rate") or 0) * 100:.2f}%',
                f'{float(row.get("theory") or 0) * 100:.2f}%',
                int(row.get("current_miss") or 0),
                int(row.get("max_miss") or 0),
            ])
        stat_table = _table(stat_headers, stat_rows_data)

        rate_headers = ["玩法", "中奖组合", "概率", "赔率", "公平赔率", "返还率", "庄家优势"]
        rate_rows_data: List[List[Any]] = []
        for row in summary.get("table") or []:
            rate_rows_data.append([
                row.get("play") or "",
                row.get("hits") or "",
                row.get("prob") or "",
                row.get("payout") or "",
                row.get("fair") or "",
                row.get("return_rate") or "",
                row.get("house_edge") or "",
            ])
        rate_table = _table(rate_headers, rate_rows_data)

        # ---- 顶部状态条：一眼回答「在不在跑 / 有没有停盘 / 待结算几笔」----
        day_block = state.get("day") or {}
        halted = bool(day_block.get("halted"))
        halt_reason = str(day_block.get("halt_reason") or "")
        pending_total = int(state.get("pending_settle") or 0)
        unresolved_total = int(state.get("unresolved") or 0)
        last_err = str(state.get("last_error") or self._last_error or "")
        updated = str(state.get("updated_at") or "")
        upd_short = updated[11:16] if len(updated) >= 16 else (updated or "—")
        today = periods.get("today") or {}
        today_bets = int(today.get("bets") or 0)
        today_profit = int(today.get("profit") or 0)
        # 止损/止盈是「软风控」：不整轮停，只是不下注——采集开奖与结算照常。
        # 状态条必须把这件事说清楚，否则用户看到「运行中」却没新下注会以为卡死。
        _stop_loss = int(getattr(self, "_stop_loss", 0) or 0)
        _take_profit = int(getattr(self, "_take_profit", 0) or 0)
        stop_loss_hit = _stop_loss > 0 and today_profit <= -abs(_stop_loss)
        take_profit_hit = _take_profit > 0 and today_profit >= abs(_take_profit)
        if not self._enabled:
            pill_bg, pill_fg, pill_txt = "rgba(128,128,128,.18)", "#616161", "未启用"
        elif halted:
            pill_bg, pill_fg, pill_txt = "rgba(239,108,0,.16)", "#ef6c00", "当日已停止"
        elif stop_loss_hit:
            pill_bg, pill_fg, pill_txt = (
                "rgba(239,108,0,.16)",
                "#ef6c00",
                "止损中·只采集不下注",
            )
        elif take_profit_hit:
            pill_bg, pill_fg, pill_txt = (
                "rgba(239,108,0,.16)",
                "#ef6c00",
                "止盈中·只采集不下注",
            )
        elif last_err:
            pill_bg, pill_fg, pill_txt = "rgba(239,108,0,.16)", "#ef6c00", "运行中（最近有报错）"
        else:
            pill_bg, pill_fg, pill_txt = "rgba(76,175,80,.16)", "#2e7d32", "运行中"
        status_html = (
            '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px">'
            f'<span style="display:inline-flex;align-items:center;gap:6px;padding:3px 10px;'
            f'border-radius:999px;font-size:12px;font-weight:600;'
            f'background:{pill_bg};color:{pill_fg}">'
            f'<span style="width:8px;height:8px;border-radius:50%;background:{pill_fg};'
            'display:inline-block"></span>'
            f"{esc(pill_txt)}</span>"
            '<span style="padding:3px 10px;border-radius:999px;font-size:12px;'
            'background:rgba(255,152,0,.16);color:#ef6c00">'
            f"待结算 {pending_total} 笔</span>"
            + (
                '<span style="padding:3px 10px;border-radius:999px;font-size:12px;'
                'background:rgba(128,128,128,.18);color:inherit;opacity:.85" '
                'title="那段时间没有采集到开奖记录，这笔注等不到结果，已不计入待开奖">'
                f"无法结算 {unresolved_total} 笔</span>"
                if unresolved_total > 0
                else ""
            )
            + '<span style="padding:3px 10px;border-radius:999px;font-size:12px;'
            'background:rgba(128,128,128,.14);color:inherit">'
            f"今日 {today_bets} 笔 · "
            f'<b style="color:{money_color(today_profit)}">'
            f'{"+" if today_profit >= 0 else ""}{today_profit}</b> 魔力</span>'
            f'<span style="font-size:12px;opacity:.7">最近更新 {esc(upd_short)}</span>'
            "</div>"
        )
        if halted and halt_reason:
            status_html += (
                '<div style="margin-top:8px;font-size:12px;color:#ef6c00">'
                f"停盘原因：{esc(halt_reason)}</div>"
            )
        elif stop_loss_hit or take_profit_hit:
            status_html += (
                '<div style="margin-top:8px;font-size:12px;color:#ef6c00">'
                + (
                    "已触及当日止损线，本轮起只采集开奖与结算、不再下注（次日自动恢复）。"
                    if stop_loss_hit
                    else "已触及当日止盈线，本轮起只采集开奖与结算、不再下注（次日自动恢复）。"
                )
                + "</div>"
            )
        elif last_err:
            status_html += (
                '<div style="margin-top:8px;font-size:12px;color:#ef6c00">'
                f"最近错误：{esc(last_err[:160])}</div>"
            )

        # ---- 本轮建议：结论（玩法+金额）→ 依据 chips → 一行提醒 ----
        sug = last.get("suggestion") if isinstance(last, dict) else None
        sug = sug if isinstance(sug, dict) else {}
        play_name = str(sug.get("play_name") or "").strip()
        bet_amount = sug.get("amount")
        if play_name and bet_amount:
            chips: List[str] = []
            reason = str(sug.get("reason") or "").strip()
            if reason:
                chips.append(reason)
            if sug.get("expected_net") is not None:
                try:
                    chips.append(f"期望净收益 {float(sug['expected_net']):+.0f} 魔力")
                except (TypeError, ValueError):
                    pass
            chips_html = "".join(
                '<span style="padding:2px 9px;border-radius:8px;font-size:12px;'
                'background:rgba(128,128,128,.14);color:inherit">'
                + esc(c)
                + "</span>"
                for c in chips
            )
            suggestion_html = (
                '<div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">'
                f'<span style="font-size:24px;font-weight:700;line-height:1.2">'
                f"{esc(play_name)}</span>"
                f'<span style="font-size:14px;opacity:.8">{esc(str(bet_amount))} 魔力</span>'
                "</div>"
                f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px">'
                f"{chips_html}</div>"
                '<div style="font-size:12px;opacity:.7;margin-top:8px">'
                "遗漏 ≠ 会出：骰子每局独立，久未开并不代表更容易开。</div>"
            )
        else:
            notice = str(
                last.get("notice") or self._last_error or "本轮还没有执行记录"
            )
            suggestion_html = (
                '<div style="font-size:13px;line-height:1.7;opacity:.85">'
                f"{esc(notice)}</div>"
            )

        # ---- 风险声明：默认折叠，把首屏留给决策信息 ----
        risk_text = (
            f"{summary.get('disclaimer') or ''}\n\n{summary.get('ban_note') or ''}"
        ).strip()
        risk_html = (
            "<details>"
            '<summary style="cursor:pointer;font-size:13px;opacity:.85">'
            "展开风险声明</summary>"
            '<div style="font-size:12px;line-height:1.8;opacity:.8;max-width:68ch;'
            'margin-top:8px;white-space:pre-wrap">'
            f"{esc(risk_text)}</div></details>"
        )

        stat_meta = (
            f"样本 {int(summary.get('sample_size') or 0)} 期 · "
            f"{str(summary.get('sample_hint') or '')}"
        )
        elements = [
            self._card("运行状态", [{"component": "VCardText", "html": status_html}]),
            self._card("账户", [{"component": "VCardText", "html": account_html}]),
            self._card(
                "战绩（今日 / 本周 / 本月 / 年度）",
                [{"component": "VCardText", "html": periods_html}],
            ),
            self._card("本轮建议", [{"component": "VCardText", "html": suggestion_html}]),
            self._card("逐把开奖结果", [{"component": "VCardText", "html": recent_html}]),
            self._card(
                "命中统计",
                [
                    {"component": "VCardText", "text": stat_meta},
                    {"component": "VCardText", "html": stat_table},
                ],
            ),
            self._card(
                "返还率对照",
                [
                    {
                        "component": "VCardText",
                        "text": "决策依据：返还率 < 100% 即长期负期望。",
                    },
                    {"component": "VCardText", "html": rate_table},
                ],
            ),
            self._card("风险声明", [{"component": "VCardText", "html": risk_html}]),
        ]
        return elements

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

    def _ensure_formhash(self, tid: int, client=None) -> str:
        """拿到本次回帖可用的 ``formhash``；实在拿不到返回空串。

        查找顺序：内存缓存 → **回复表单页**（``?action=reply``）→ 帖子详情页 →
        首页/控制面板兜底。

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

        hints: List[str] = []
        attempts: List[tuple[str, Callable[[], str]]] = [
            ("回复页", lambda: client.fetch_reply_page(key, forumid=self._forumids[0])),
            ("帖子页", lambda: client.fetch_thread(key, forumid=self._forumids[0])),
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

    def _pick_open_target(self, client=None) -> int:
        """**现抓**板块列表，返回此刻唯一还能下注的帖子 id；没有则 0。

        为什么不能复用本轮早先的候选：帖子到点会被自动锁定，而本轮扫描
        用的列表/详情页可能是几分钟前抓的。2026-12-05 的日志实证——

            17:51:53 抓列表（86300 当时尚未开奖）
            17:54:36 往 86300 回帖 → 「该主题已被锁定」

        所以下注前必须重新看一次列表：含「本轮开奖」且**没有**骰子结果的那一行
        才是正在收注的帖子（开奖即锁帖并补上 ``【 大 6,4,6 】``）。
        """
        client = client if client is not None else self._client
        if client is None:
            return 0
        try:
            raw = client.fetch_list(self._forumids[0], page=0)
        except (AuthError, QuotaExceeded):
            raise
        except Exception as exc:
            self._log("warning", f"现抓列表页失败，改用本轮扫描结果：{exc}")
            return 0
        tid = parsers.parse_open_target(raw)
        if tid:
            self._log("info", f"现抓列表确认可下注帖：{tid}")
        else:
            self._log("warning", "现抓列表里没有可下注帖（本轮都已开奖/锁定）")
        return tid

    def _find_pending_target(self, candidates, client=None) -> int:
        """按列表顺序确认「尚未开奖、可下注」的帖子，返回 tid；找不到返回 0。

        为什么需要这层兜底：``_scan_thread`` 只在本轮**预算内**扫到的帖子里
        记录 bet_targets，而待扫队列是 ``random.shuffle`` 过的。样本一多，
        整轮可能都碰不到那条正在接受下注的新帖，于是就出现「有建议、没地方
        回帖、静默不下注」——这正是用户反复看到的那个现象。

        这里按列表页顺序（最新在前）补确认最多 3 条，命中即返回，并顺手缓存
        formhash，真正回帖时不必再请求一次。
        """
        client = client if client is not None else self._client
        if client is None:
            return 0
        for tid in [int(t) for t in list(candidates or [])[:3] if int(t) > 0]:
            try:
                raw = client.fetch_thread(tid, forumid=self._forumids[0])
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
                return tid
        return 0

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

    def _discover_tids(self, pages: int | None = None, store=None, client=None) -> List[int]:
        """列表页只负责发现 tid，绝不在这里解析骰子。

        首次补样本时会临时多翻几页；平时只翻配置页数，省请求。
        """
        client = client if client is not None else self._client
        if client is None:
            return []
        ordered: List[int] = []
        seen: set[int] = set()
        page_limit = max(1, int(pages if pages is not None else self._max_pages))
        req_limit = int(self._max_requests_per_day)
        for forumid in self._forumids:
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
                except parsers.ParseError as exc:
                    # 这一页一条「本轮开奖」帖都没有 = 已经翻到尽头，别再往下翻。
                    self._log("info", f"板块 {forumid} 第 {page} 页无骰子帖，停止翻页")
                    break
                for tid, _title in refs:
                    if tid not in seen:
                        seen.add(tid)
                        ordered.append(tid)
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
        settled = self._settle_offline(store)
        for item in store.pending_settle():
            tid = int(item.get("tid") or 0)
            if tid <= 0:
                continue
            if settled >= SETTLE_MAX_PER_ROUND:
                # 积压较多时分批补，剩下的下一轮继续（帖子开奖后不会再变）
                self._log(
                    "info",
                    f"本轮已补结算 {settled} 笔，剩余待结算留到下一轮",
                )
                break
            # 只认**自己那一楼**的评分：同帖别人的评分（本插件经常和别人一起押）
            # 绝不能算到我们账上。定位靠下注正文，用户名做二次确认。
            bet_text = str(item.get("bet_text") or "").strip()
            if not bet_text:
                play = str(item.get("play") or "").strip()
                amount = int(item.get("bet") or 0)
                bet_text = f"{play} {amount}".strip() if play else ""
            try:
                raw = client.fetch_thread(
                    tid,
                    forumid=self._forumids[0],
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
                            forumid=self._forumids[0],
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
            settled += 1
            self._log("info", f"帖子 {tid} 已结算：{result[0]} {result[1]} 魔力")
            # 只在真正中奖时推一条；输的那局静默，避免每局都响一次。
            if result[0] == "win":
                self._notify_win(item, result[1], store=store)
        return settled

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

    def _scan_thread(self, tid: int, out: Dict[str, Any], store=None, client=None) -> None:
        """详情页解析：formhash、骰子、结算。解析失败只记错误，不猜值。"""
        store = store if store is not None else self._store
        client = client if client is not None else self._client
        if store is None or client is None:
            return
        try:
            raw = client.fetch_thread(tid, forumid=self._forumids[0])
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
                out["bet_targets"].append((draw_at, tid))
                return
            # 真·解析失败（页面有【】但格式对不上）：用 ST_FAILED 暴露出来。
            store.upsert_thread(tid, status=ST_FAILED, parse_error=str(exc)[:200])
            store.record_error(f"骰子解析失败 tid={tid}: {exc}")
            self._log("warning", f"帖子 {tid} 骰子解析失败：{exc}")
            return

        play = dice.classify(roll)
        # 用标题里的真实开奖时间，抽不到才退化为抓取时间——别再拿抓取时间冒充开奖时间
        draw_at = parsers.extract_draw_time(raw) or _fmt_dt(_now())
        if store.add_history(tid, roll, play, at=draw_at):
            out["new_records"] = int(out.get("new_records") or 0) + 1
        if store.thread_status(tid) in (None, ST_SEEN):
            store.upsert_thread(tid, status=ST_PARSED, roll=list(roll), play=play)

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
                tids = self._tids_backlog
                recent_tids = list(tids)
            else:
                tids = self._discover_tids(page_limit, client=client)
                recent_tids = list(tids)
            # 列表页顺序是「最新帖在前」。留前几个给下注兜底：本轮预算若没扫到
            # 未开奖帖，就靠它们再确认一次，否则会出现「有建议却没地方回帖」。
            out["recent_tids"] = recent_tids[:5]
            fresh = [tid for tid in tids if store.thread_status(tid) is None]
            # 顺序随机，降低被识别为固定脚本的概率；限速由客户端 Throttle 负责
            random.shuffle(fresh)
            out["scanned"] = len(fresh)
            req_limit = int(self._max_requests_per_day)
            for tid in fresh[:budget]:
                if self._stop_event.is_set():
                    self._log("info", "收到停止信号，本轮扫描提前结束")
                    break
                # 0 表示不限；只有 >0 时才按配额截止（原写法 max(1,0)=1 会把"不限"变成只跑一条）
                if req_limit > 0 and client.daily_count >= req_limit:
                    self._log("warning", "当日请求配额已用尽，提前结束本轮扫描")
                    break
                self._scan_thread(tid, out, store=store, client=client)
                # 失败即停：连续失败达到阈值立刻终止本轮，不再继续消耗配额与请求。
                # 之前只在循环结束后判断，会先打满 budget 次失败请求才停，白白浪费一整天额度。
                if int(store.summary().get("consecutive_failures") or 0) >= max(
                    1, int(self._failure_limit)
                ):
                    self._log("warning", "连续失败达到上限，提前终止本轮扫描")
                    break
            if bootstrapping:
                # 只保留仍未解析的 tid；已 parsed/failed 的从队列里剔掉，下轮直接啃剩余。
                self._tids_backlog = [
                    t for t in self._tids_backlog if store.thread_status(t) is None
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
                    # (draw_at, tid) 按开奖时间字符串排序，取最新
                    scan_target = sorted(targets, key=lambda x: x[0])[-1][1] if targets else 0
                    # **现抓列表**优先：本轮扫描用的页面可能已经过期，帖子早已被锁定。
                    target = self._pick_open_target(client) or scan_target
                    if not target:
                        # 兜底：本轮预算是随机顺序扫的，很可能整轮都没碰到那条
                        # 正在接受下注的新帖。按列表页顺序（最新在前）再确认几条，
                        # 别让「有建议」和「能下注」因为抽样而错开。
                        target = self._find_pending_target(out.get("recent_tids") or [], client)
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
                            # 目标帖随时可能到点被自动锁定（站点开奖即锁帖）。
                            # 被锁就换**列表里真实存在的骰子帖**重试，最多顺延两次。
                            # 不能盲目用 tid+1：2026-12-05 日志里 86303 被锁后顺延到
                            # 86304，而 86304 是普通主题帖，差点往无关帖子里回「豹子 813」。
                            dice_tids = sorted(
                                {
                                    int(x)
                                    for x in (out.get("recent_tids") or [])
                                    if int(x) >= int(target)
                                }
                            )
                            candidates = [int(target)]
                            for extra in dice_tids:
                                if extra != int(target) and len(candidates) < 3:
                                    candidates.append(extra)
                            sent = False
                            last_verdict = ""
                            for idx, tid_try in enumerate(candidates):
                                if idx and store.is_settled_or_submitted(tid_try):
                                    continue
                                formhash = (
                                    self._formhash_cache.get(tid_try)
                                    or self._formhash_cache.get(0)
                                    or ""
                                )
                                resp = client.reply_bet(
                                    tid_try,
                                    bet_text,
                                    formhash,
                                    forumid=self._forumids[0],
                                )
                                sent, verdict = reply_result(resp, bet_text)
                                if sent:
                                    target = tid_try
                                    break
                                last_verdict = verdict
                                status = getattr(resp, "status", 0)
                                final = mask(getattr(resp, "url", "") or "", limit=160)
                                # 令牌类拒绝才值得去找令牌；本站在整站都不渲染
                                # formhash，所以正常情况下这里一次都不会触发。
                                if ("来路不明" in verdict or "formhash" in verdict) and not formhash:
                                    formhash = self._ensure_formhash(tid_try, client)
                                    if formhash:
                                        resp = client.reply_bet(
                                            tid_try, bet_text, formhash,
                                            forumid=self._forumids[0],
                                        )
                                        sent, verdict = reply_result(resp, bet_text)
                                        if sent:
                                            target = tid_try
                                            break
                                        last_verdict = verdict
                                if "锁定" in verdict and idx + 1 < len(candidates):
                                    # 被锁 = 这一帖已经开奖，换列表里下一个骰子帖再来
                                    self._log(
                                        "info",
                                        f"帖子 {tid_try} 已开奖锁定，顺延到 {candidates[idx + 1]} 重试",
                                    )
                                    continue
                                self._log(
                                    "warning",
                                    f"帖子 {tid_try} 回帖未被接受（HTTP {status} → {final}）：{verdict}",
                                )
                                break
                            if not sent:
                                # **绝不**把被拒的回帖记成已下注：记了就会让
                                # 面板盈亏和站点真实流水对不上。
                                store.record_error(f"回帖被拒 tid={target}：{last_verdict}")
                            else:
                                # 回帖成功之后才记账，失败绝不记成已下注
                                store.record_bet(
                                    target,
                                    str(result.get("play") or ""),
                                    int(result.get("amount") or 0),
                                    bet_text=bet_text,
                                )
                                out["bets"].append(
                                    {
                                        "tid": target,
                                        "play": result.get("play"),
                                        "amount": result.get("amount"),
                                    }
                                )
                                self._log(
                                    "info",
                                    f"已回帖下注：帖子 {target}，{bet_text}，"
                                    f"formhash {'有' if formhash else '空'}（{verdict}）",
                                )
                                if self._mark_notice_read:
                                    self._mark_read_best_effort(formhash, store=store, client=client)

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

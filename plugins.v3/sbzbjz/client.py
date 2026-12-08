"""网络层：只负责把 HTTP 请求发出去，并把响应原样带回来。

这一层**不做三件事**：
1. 不解析页面 —— 解析在 :mod:`parsers`，失败要抛 :class:`parsers.ParseError`；
2. 不做决策 —— 下不下注、下多少在 :mod:`strategy`；
3. 不落盘 —— 状态在 :mod:`store`。

它只做三件事：**限速**、**退避**、**脱敏**。

## 为什么要限速

站点的骰子板块是人工娱乐区，不是 API。短时间高频请求会被当成爬虫，
轻则 403、重则封号。所以：

- 每个请求之间随机等 10–30 秒（默认，可配），**串行**，不并发；
- 落点避开整点/整分/整秒 —— 人类不会恰好在 ``12:00:00`` 点开帖子；
- 单日请求总数有硬上限，超了直接抛 :class:`QuotaExceeded`，不"再试一次"。

## 为什么要退避

5xx 和超时是瞬时故障，立刻重试只会加重对方负担、也让自己更像攻击。
用 ``2^n`` 秒退避（1、2、4、8、16），最多 5 次。
401/403 是凭据问题，重试没有意义 —— 直接抛 :class:`AuthError` 让上层去换 Cookie。

## 为什么要脱敏

Cookie 里含 ``cdb_sid`` / ``cdb_auth``，泄露等于把账号交出去。
所有进日志、进通知、进页面的文本都必须先过 :func:`mask`。
本模块自己写日志时也一律先脱敏。

## 零依赖

只用标准库 ``urllib.request``。宿主环境与 MoviePilot 共享 Python 进程，
多装一个第三方包就多一份和宿主依赖冲突的风险。
"""

from __future__ import annotations

import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html import unescape as html_unescape
from typing import Any, Callable, Mapping

# -- 默认参数（全部可被配置覆盖）--------------------------------------------

DEFAULT_BASE_URL = "https://hdsky.me"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 20.0          # 单请求硬超时（秒），文档要求
DEFAULT_MIN_INTERVAL = 10.0     # 两次请求的最小间隔
DEFAULT_MAX_INTERVAL = 30.0     # 两次请求的最大间隔
DEFAULT_MAX_RETRY = 5           # 2^5 = 32 秒，再多就该停了
DEFAULT_RETRY_BASE = 1.0

# 这些状态码重试没有意义：凭据错了 / 页面没了 / 被明确拒绝
NO_RETRY_STATUS = (400, 401, 403, 404, 410)

# 整分/整点附近的时间窗（秒），落进来就往后推一点
_ROUND_SECONDS = 3.0
_ROUND_NUDGE = (4.0, 9.0)


# -- 异常 -------------------------------------------------------------------


class NetworkError(Exception):
    """网络层的所有异常基类。上层只需捕获这一个类型。"""


class AuthError(NetworkError):
    """401/403：Cookie 失效或权限不足。**不要重试**，去换 Cookie。"""


class QuotaExceeded(NetworkError):
    """单日请求配额用尽。当日不再发请求，次日由上层调用 :meth:`SkyClient.reset_daily`。"""


class ResponseError(NetworkError):
    """服务端返回了非 2xx，且不属于可重试的情况。"""

    def __init__(self, status: int, url: str, body: str = "") -> None:
        self.status = status
        self.url = url
        self.body = body[:500]
        super().__init__(f"HTTP {status} <- {url}")


# -- 脱敏 -------------------------------------------------------------------

# 只匹配"键=值"或"键: 值"形态，避免把正常正文里的数字也打码。
# 值与键的分隔用 ``[:=]``；**值**允许匹配 NexusPHP/论坛常见的 URL/Cookie 编码
# 字符集 ``[^;\s"'&<>]+``（覆盖 base64、%XX、连字符、下划线等），同时以长度
# 下限 ``{4,}`` 与"必须紧跟键名"两个约束，避免误伤普通中文正文、tid、点数、
# URL 路径（键名前的 ``\b`` 与值里的分隔符都要求是键值形态才会命中）。
_MASK_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # cdb_sid=xxxx; cdb_auth=yyyy; c_secure_pass=zzz 等 NexusPHP 凭证
    (re.compile(r"(?i)\b((?:cdb|discuz)_[a-z0-9_]{2,24}\s*=\s*)([^;\s\"'&<>]{3,})"), r"\1***"),
    # c_secure_uid / c_secure_pass / c_secure_login
    (re.compile(r"(?i)\b(c_secure_[a-z0-9_]{2,24}\s*[:=]\s*)([^;\s\"'&<>]{3,})"), r"\1***"),
    # cookie: xxxx   /  Cookie=xxxx
    (re.compile(r"(?i)\b(cookies?\s*[:=]\s*)([^;\s\"';]{4,})"), r"\1***"),
    # authorization: Bearer xxxx
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer\s+)?([^\s\"';]{4,})"), r"\1***"),
    # 常见 token / auth / passkey / session / sid 键（键值形态才命中）
    (
        re.compile(
            r"(?i)\b((?:access[_-]?token|refresh[_-]?token|token|auth|auth[_-]?key|"
            r"passkey|apikey|api[_-]?key|session|session[_-]?id|sid|"
            r"secret|client[_-]?secret)\s*[:=]\s*)([^;\s\"'&<>]{6,})"
        ),
        r"\1***",
    ),
    # formhash=xxxx（提交凭据，不是密码，但也不该进日志）
    (re.compile(r"(?i)\b(formhash\s*=\s*)([0-9a-z]{4,})"), r"\1***"),
    (re.compile(r"(?i)\b(password\s*[:=]\s*)([^&\s\"']{2,})"), r"\1***"),
)

# 完全按值打码的键（用于 dict 形式的配置回显）
_SENSITIVE_KEYS = frozenset(
    {
        "cookie",
        "cookies",
        "authorization",
        "auth",
        "token",
        "access_token",
        "refresh_token",
        "passkey",
        "apikey",
        "api_key",
        "session",
        "session_id",
        "sid",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "formhash",
        "cdb_sid",
        "cdb_auth",
        "c_secure_pass",
        "c_secure_uid",
    }
)


def mask(value: Any, *, limit: int = 0) -> str:
    """把文本里的凭据替换成 ``***``。

    Args:
        value: 任意对象，会先 ``str()``。
        limit: 大于 0 时截断到该长度（截断在脱敏**之后**，避免半截密钥漏出）。

    Returns:
        脱敏后的字符串。**所有**写进日志/通知/页面的外部文本都要过这里。
    """
    text = "" if value is None else str(value)
    for pattern, repl in _MASK_RULES:
        text = pattern.sub(repl, text)
    if limit > 0 and len(text) > limit:
        text = text[:limit] + f"...(+{len(text) - limit} 字)"
    return text


def mask_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    """对配置字典做键级脱敏，用于页面回显 / 状态快照。"""
    out: dict[str, Any] = {}
    for key, val in data.items():
        if str(key).lower() in _SENSITIVE_KEYS:
            out[key] = "***" if val else ""
        elif isinstance(val, Mapping):
            out[key] = mask_mapping(val)
        else:
            out[key] = val
    return out


# -- 限速器 -----------------------------------------------------------------


class Throttle:
    """串行限速：保证两次请求之间至少隔 ``min_interval`` 秒。

    用单调时钟计时，不受系统时间调整影响；``sleeper`` 可注入便于测试。
    """

    def __init__(
        self,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_interval: float = DEFAULT_MAX_INTERVAL,
        *,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.max_interval = max(self.min_interval, float(max_interval))
        self._rng = rng or random.Random()
        self._clock = clock
        self._sleeper = sleeper
        self._wall = wall_clock
        self._lock = threading.Lock()
        self._last: float | None = None

    def _target_gap(self) -> float:
        return self._rng.uniform(self.min_interval, self.max_interval)

    def _avoid_round_second(self, gap: float) -> float:
        """若预计落点秒数贴近整分，就把间隔往后推几秒。

        人类的操作时间不会恰好落在 ``:00`` 或 ``:59.8`` 上，
        连续出现整秒落点是明显的机器特征。
        """
        try:
            landing = (self._wall() + gap) % 60.0
        except Exception:  # pragma: no cover - 时钟异常时不影响主流程
            return gap
        if landing < _ROUND_SECONDS or landing > 60.0 - _ROUND_SECONDS:
            gap += self._rng.uniform(*_ROUND_NUDGE)
        return gap

    def wait(self) -> float:
        """阻塞到允许发下一个请求，返回实际等待秒数。"""
        with self._lock:
            gap = self._avoid_round_second(self._target_gap())
            if self._last is None:
                delay = self._avoid_round_second(gap)
            else:
                elapsed = self._clock() - self._last
                delay = max(0.0, gap - elapsed)
                if delay > 0:
                    delay = self._avoid_round_second(delay)
            if delay > 0:
                self._sleeper(delay)
            self._last = self._clock()
            return delay

    def mark(self) -> None:
        """记录"刚刚发过一次请求"，不等待。用于外部插入的请求。"""
        with self._lock:
            self._last = self._clock()

    def reset(self) -> None:
        with self._lock:
            self._last = None


# -- 响应 -------------------------------------------------------------------


@dataclass
class Response:
    """一次成功的 HTTP 响应。"""

    url: str
    status: int
    text: str
    elapsed: float
    attempts: int = 1

    def __repr__(self) -> str:  # 不要打印正文，正文可能含凭据
        return f"<Response {self.status} {self.url} {len(self.text)}B {self.elapsed:.1f}s>"


# -- 客户端 -----------------------------------------------------------------


class SkyClient:
    """Sky 站点的 HTTP 客户端。

    Args:
        base_url: 站点根地址，默认 ``https://hdsky.me``。
        cookie_provider: **每次请求前调用**的无参函数，返回 Cookie 字符串。
            之所以是函数而不是字符串，是因为 Cookie 会过期、用户会在
            MoviePilot 站点管理里改，缓存住就会用旧凭据一直撞 403。
        timeout: 单请求超时（秒）。
        min_interval / max_interval: 请求间隔随机区间。
        max_retry: 可重试故障的最大重试次数（不含首次）。
        daily_limit: 单日请求硬上限，``0`` 表示不限。
        on_request: 每次真正发出请求后回调 ``(url, status, elapsed)``，
            上层用它累加 :meth:`store.Store.record_request`。
        logger: 任何带 ``info``/``warning``/``debug`` 方法的对象。

    实例本身不持有 Cookie 值，只持有取 Cookie 的函数。
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        cookie_provider: Callable[[], str | None] | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_interval: float = DEFAULT_MAX_INTERVAL,
        max_retry: int = DEFAULT_MAX_RETRY,
        daily_limit: int = 0,
        user_agent: str = DEFAULT_UA,
        on_request: Callable[[str, int, float], None] | None = None,
        logger: Any = None,
        rng: random.Random | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = max(1.0, float(timeout))
        self.max_retry = max(0, int(max_retry))
        self.daily_limit = max(0, int(daily_limit))
        self.user_agent = user_agent
        self._cookie_provider = cookie_provider
        self._on_request = on_request
        self._logger = logger
        self._rng = rng or random.Random()
        self._sleeper = sleeper
        self._throttle = Throttle(
            min_interval,
            max_interval,
            rng=self._rng,
            sleeper=sleeper,
            clock=clock,
        )
        self._lock = threading.Lock()
        self._daily_count = 0

    # -- 配额 ---------------------------------------------------------------

    @property
    def daily_count(self) -> int:
        with self._lock:
            return self._daily_count

    def reset_daily(self) -> None:
        """跨日时由上层调用，清零当日计数。"""
        with self._lock:
            self._daily_count = 0

    def _consume_quota(self) -> None:
        with self._lock:
            if self.daily_limit > 0 and self._daily_count >= self.daily_limit:
                raise QuotaExceeded(
                    f"当日请求数已达上限 {self.daily_limit} 次，今日不再请求"
                )
            self._daily_count += 1

    # -- 日志 ---------------------------------------------------------------

    def _log(self, level: str, message: str) -> None:
        if not self._logger:
            return
        fn = getattr(self._logger, level, None)
        if callable(fn):
            try:
                fn(mask(message))
            except Exception:  # pragma: no cover - 日志失败不能影响主流程
                pass

    # -- 请求 ---------------------------------------------------------------

    def _headers(self, referer: str | None) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer or f"{self.base_url}/",
            "Connection": "keep-alive",
        }
        cookie = ""
        if self._cookie_provider is not None:
            try:
                cookie = (self._cookie_provider() or "").strip()
            except Exception as exc:  # 取 Cookie 失败不该炸在请求里
                self._log("warning", f"读取 Cookie 失败：{exc}")
                cookie = ""
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def _decode(self, raw: bytes, charset: str | None) -> str:
        for enc in (charset, "utf-8", "gb18030"):
            if not enc:
                continue
            try:
                return raw.decode(enc, errors="replace")
            except (LookupError, UnicodeDecodeError):
                continue
        return raw.decode("utf-8", errors="replace")

    def _charset_of(self, headers: Mapping[str, str] | Any) -> str | None:
        try:
            ctype = headers.get("Content-Type", "") or ""
        except Exception:
            return None
        match = re.search(r"charset=([\w-]+)", ctype, re.I)
        return match.group(1) if match else None

    def _open_once(
        self,
        method: str,
        url: str,
        data: bytes | None,
        referer: str | None,
        timeout: float | None = None,
    ) -> Response:
        started = time.monotonic()
        req = urllib.request.Request(url, data=data, method=method)
        for key, val in self._headers(referer).items():
            req.add_header(key, val)
        if data is not None and "Content-Type" not in req.headers:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")

        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
            raw = resp.read()
            charset = self._charset_of(resp.headers)
            status = int(getattr(resp, "status", 200) or 200)
            final_url = resp.geturl() or url
        elapsed = time.monotonic() - started
        return Response(
            url=final_url,
            status=status,
            text=self._decode(raw, charset),
            elapsed=elapsed,
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        referer: str | None = None,
        timeout: float | None = None,
        max_retry: int | None = None,
    ) -> Response:
        """发一个请求，带限速、重试、配额与脱敏日志。

        Args:
            timeout: 覆盖本次请求的超时（秒）；``None`` 用客户端默认。
                结算等「宁可不等待也别拖垮整轮」的抓取会传入更短的值。
            max_retry: 覆盖本次请求的最大重试次数；``None`` 用客户端默认。

        Raises:
            QuotaExceeded: 当日配额用尽。
            AuthError: 401/403，凭据问题，**不重试**。
            ResponseError: 其它非 2xx。
            NetworkError: 重试用尽后仍失败。
        """
        url = path if path.startswith(("http://", "https://")) else f"{self.base_url}/{path.lstrip('/')}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}{'&' if '?' in url else '?'}{query}"
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")

        self._consume_quota()
        self._throttle.wait()

        tries = self.max_retry if max_retry is None else max(0, int(max_retry))
        req_timeout = self.timeout if timeout is None else max(1.0, float(timeout))
        last_error: Exception | None = None
        for attempt in range(tries + 1):
            try:
                resp = self._open_once(method, url, body, referer, timeout=req_timeout)
                if self._on_request:
                    try:
                        self._on_request(url, resp.status, resp.elapsed)
                    except Exception:  # pragma: no cover
                        pass
                self._log(
                    "debug",
                    f"{method} {mask(url, limit=200)} -> {resp.status} "
                    f"{len(resp.text)}B {resp.elapsed:.1f}s (第 {attempt + 1} 次)",
                )
                resp.attempts = attempt + 1
                return resp
            except urllib.error.HTTPError as exc:
                status = int(exc.code or 0)
                try:
                    body_text = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    body_text = ""
                if status in (401, 403):
                    # 凭据问题，重试只会更快被封
                    self._log("warning", f"{method} {mask(url, limit=200)} -> {status}，Cookie 可能已失效")
                    raise AuthError(
                        f"HTTP {status}：Cookie 可能已失效或权限不足（{mask(url, limit=200)}）"
                    ) from exc
                if status in NO_RETRY_STATUS:
                    raise ResponseError(status, mask(url, limit=200), body_text) from exc
                last_error = ResponseError(status, mask(url, limit=200), body_text)
                self._log("warning", f"{method} {mask(url, limit=200)} -> {status}，准备退避重试")
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                last_error = NetworkError(f"连接失败：{mask(reason, limit=200)}")
                self._log("warning", f"{method} {mask(url, limit=200)} 连接失败：{mask(reason, limit=200)}")
            except TimeoutError as exc:
                last_error = NetworkError(f"请求超时（{self.timeout:.0f} 秒）")
                self._log("warning", f"{method} {mask(url, limit=200)} 超时")
            except OSError as exc:
                last_error = NetworkError(f"网络异常：{mask(exc, limit=200)}")
                self._log("warning", f"{method} {mask(url, limit=200)} 网络异常：{mask(exc, limit=200)}")

            if attempt >= tries:
                break
            backoff = DEFAULT_RETRY_BASE * (2 ** attempt)
            self._log("info", f"第 {attempt + 1} 次失败，{backoff:.0f} 秒后重试")
            self._sleeper(backoff)

        raise NetworkError(
            f"重试 {tries} 次仍失败：{last_error or '未知错误'}"
        )

    def get(self, path: str, **kwargs: Any) -> str:
        return self.request("GET", path, **kwargs).text

    def post(self, path: str, **kwargs: Any) -> str:
        return self.request("POST", path, **kwargs).text

    # -- 站点具体入口（路径与字段全部可配，因为真实接口尚未取样）-------------

    def fetch_list(self, forumid: int, page: int = 0, *, path: str = "forums.php") -> str:
        """抓板块列表页。只用于**发现 tid**，不在这里解析点数。

        NexusPHP 的 ``page=0`` 才是第一页（最新），``page=1`` 是第二页，
        所以这里允许 page=0，别再 ``max(1, ...)`` 把首页吞掉。
        """
        return self.get(
            path,
            params={"action": "viewforum", "forumid": int(forumid), "page": max(0, int(page))},
        )

    def fetch_home(self, *, path: str = "index.php") -> str:
        """抓首页（或任意页）的原始 HTML，仅用于解析用户条里的用户名/魔力值。

        板块列表页同样带用户条，所以即使首页不可用，也能用列表页兜底解析。
        """
        return self.get(path, referer=f"{self.base_url}/")

    def fetch_thread(
        self,
        tid: int,
        page: int = 0,
        *,
        forumid: int = 71,
        path: str = "forums.php",
        timeout: float | None = None,
        max_retry: int | None = None,
    ) -> str:
        """抓帖子详情页。HDSky 是 NexusPHP，帖子键是 ``topicid`` 而非 ``tid``。

        注意页码：NexusPHP 的 ``page=0`` 才是**第一页**（列表里显示为「1」），
        ``page=1`` 是第二页。首楼（开奖播报/评分）在第一页，所以默认取 0。

        ``timeout`` / ``max_retry`` 可覆盖本次抓取的超时与重试次数——结算时
        传入更短的值，避免某个卡死的老帖把整轮请求拖垮。
        """
        return self.get(
            path,
            params={
                "action": "viewtopic",
                "forumid": int(forumid),
                "topicid": int(tid),
                "page": max(0, int(page)),
            },
            referer=(
                f"{self.base_url}/forums.php?action=viewforum&forumid={int(forumid)}"
            ),
            timeout=timeout,
            max_retry=max_retry,
        )

    def fetch_reply_page(
        self,
        tid: int,
        *,
        forumid: int = 71,
        path: str = "forums.php",
    ) -> str:
        """抓**回复表单页**（``?action=reply``）。

        为什么单独要这一页：2026-12-05 的实测结论是 HDSky 的帖子列表页、
        帖子详情页、``index.php``、``usercp.php`` 的 HTML 里**一次都不出现**
        ``formhash`` 字样（日志里连续十几轮都是「全文一次都没出现」）。
        NexusPHP 把 ``formhash`` 只渲染在真正带表单的页面上，而本站在
        帖子页关掉了快捷回复框，所以令牌只能从 ``?action=reply`` 这一页拿。
        """
        return self.get(
            path,
            params={
                "action": "reply",
                "forumid": int(forumid),
                "topicid": int(tid),
            },
            referer=(
                f"{self.base_url}/forums.php?action=viewtopic"
                f"&forumid={int(forumid)}&topicid={int(tid)}"
            ),
        )

    def reply_bet(
        self,
        tid: int,
        message: str,
        formhash: str,
        *,
        forumid: int = 71,
        path: str = "forums.php",
        extra: Mapping[str, Any] | None = None,
    ) -> Response:
        """回复帖子（魔力玩法参与）。返回完整 :class:`Response`，不是纯文本。

        **提交目标是** ``forums.php?action=post``，不是 ``?action=reply``。
        2026-12-05 从实站页面取样确认：帖子页/回复页的回复表单都是

            <form id="compose" name="compose" method="post" action="?action=post"
                  onsubmit="return postvalid(this);">
              <input type="hidden" name="id" value="86296" />
              <input type="hidden" name="type" value="reply" />
              ...

        ``?action=reply`` 只是**看表单**的页面；往它 POST 只会再拿回一张表单页
        （HTTP 200、没有任何报错），于是「看起来提交成功、实际上没有回复」。
        站点这一版 NexusPHP 甚至不渲染 ``formhash``，所以令牌为空也照发。

        Args:
            tid: 帖子 ID（本站在表单里叫 ``id``）。
            message: 回复正文，例如 ``"豹子 958"``（1 楼规定：玩法 + 空格 + 金额）。
            formhash: 表单令牌。站点不渲染时传空串。
            forumid: 板块 ID（保留参数，本站提交不校验）。
            path: 提交入口。
            extra: 额外表单字段。
        """
        token = (formhash or "").strip()
        # 字段完全照抄站点表单：``id``=topicid、``type``=reply、``body``=正文，
        # 外加提交按钮的 ``submit``（NexusPHP 服务端不读它，但浏览器一定会带，
        # 带上更贴近真实提交，不会有副作用）。
        payload: dict[str, Any] = {
            "id": int(tid),
            "type": "reply",
            "body": message,
            "submit": "提交",
        }
        if token:
            payload["formhash"] = token
        if extra:
            payload.update(extra)
        params: dict[str, Any] = {"action": "post"}
        if token:
            params["formhash"] = token
        # 返回完整 Response 而不是纯文本：失败时要靠 ``status`` 和最终落点 URL
        # 判断到底是「被重定向去登录了」「被拒」还是「静默吞掉」。
        return self.request(
            "POST",
            path,
            params=params,
            data=payload,
            referer=(
                f"{self.base_url}/forums.php?action=viewtopic"
                f"&forumid={int(forumid)}&topicid={int(tid)}"
            ),
        )

    def mark_notice_read(self, *, path: str = "messages.php", formhash: str = "") -> str:
        """批量标记站内信已读（**可选功能，默认关闭**）。

        站点是 NexusPHP，故默认入口改为 ``messages.php``；具体参数未取样，
        失败时上层降级为"跳过"，绝不让整个轮次失败。
        """
        return self.get(
            path,
            params={
                "action": "markread",
                "formhash": formhash or None,
            },
        )


# -- 表单令牌提取 -----------------------------------------------------------

# formhash 是论坛表单令牌，属于**技术参数**而非业务字段，
# 所以放在网络层而不是 parsers（parsers 只管骰子/帖子/盈亏）。
#
# 为什么不是一个正则：不同主题/模板写 formhash 的方式完全不一样，实测过的写法有
#   <input type="hidden" name="formhash" value="1a2b3c4d" />      ← NexusPHP 标准
#   <input value="1a2b3c4d" name="formhash" />                     ← 属性顺序反了
#   <input type=hidden name=formhash value=1a2b3c4d>               ← 属性不带引号
#   <script>var formhash = "1a2b3c4d";</script>                     ← 内联 JS
#   <div data-formhash="1a2b3c4d">                                  ← 自定义面板（骰子区就是这类）
# 只写死其中一种，就会出现「页面明明有 formhash，插件却说找不到」——
# 2026-12-05 那次日志里连续十几轮 "帖子 86291 找不到 formhash，跳过下注" 就是它。
#
# token 长度也不再钉死 6–16 位：NexusPHP 是 8 位十六进制，但主题改成
# ``substr(md5(), 0, 10)`` 之类的站点也有，宽松到 6–40 位并允许 ``._-``。
_TOKEN = r"([0-9A-Za-z][0-9A-Za-z._-]{5,39})"

FORMHASH_PATTERNS: tuple[re.Pattern[str], ...] = (
    # name/id=formhash 在前，value= 在后（中间允许夹 type、class 等属性）
    re.compile(
        r"(?:name|id)\s*=\s*[\"']?formhash[\"']?[^>]{0,120}?value\s*=\s*[\"']?" + _TOKEN,
        re.I,
    ),
    # value= 在前，name/id=formhash 在后
    re.compile(
        r"value\s*=\s*[\"']?" + _TOKEN + r"[\"']?[^>]{0,120}?(?:name|id)\s*=\s*[\"']?formhash[\"']?",
        re.I,
    ),
    # 内联 JS / JSON：formhash = "xxx" / "formhash": "xxx" / {"formhash":"xxx"}
    # key 两侧可能带引号，所以先把引号吞掉再认分隔符。
    re.compile(r"[\"']?formhash[\"']?\s*[=:]\s*[\"']" + _TOKEN, re.I),
    # data 属性：data-formhash="xxx"（含 data.formhash 这种驼峰读取）
    re.compile(r"data[-.]formhash\s*[=:]\s*[\"']" + _TOKEN, re.I),
    # 兜底：formhash 后面直接跟一个裸 token（无引号、无等号也可）
    re.compile(r"formhash\s*[=:]\s*" + _TOKEN, re.I),
)

#: 向后兼容：早期代码与测试只引用这一个正则。
FORMHASH_PATTERN = FORMHASH_PATTERNS[0]


def find_formhash(html: str) -> str | None:
    """从页面里找 ``formhash``，找不到返回 ``None``。

    找不到不是错误（可能是未登录，也可能这一页本来就没有表单），
    上层据此决定是换个页面再找、跳过，还是报 Cookie 失效。
    """
    if not html:
        return None
    for pattern in FORMHASH_PATTERNS:
        match = pattern.search(html)
        if not match:
            continue
        value = (match.group(1) or "").strip()
        # 极少数页面会把 "formhash" 这个词本身当成属性值回显，排除掉
        if value and value.lower() != "formhash":
            return value
    return None


def formhash_hint(html: str) -> str:
    """给日志用的诊断信息：页面里到底有没有 ``formhash`` 字样、出现在什么上下文。

    这条存在的唯一理由是省掉一轮瞎猜——「页面里一次都没出现」和
    「出现了但正则没认出来」是两种完全不同的故障，处理方式也不同。
    """
    if not html:
        return "响应为空"
    lower = html.lower()
    hits = lower.count("formhash")
    if hits == 0:
        return f"页面长度 {len(html)}，全文一次都没出现 formhash 字样"
    pos = lower.find("formhash")
    snippet = html[max(0, pos - 60): pos + 120].replace("\r", " ").replace("\n", " ")
    return f"页面长度 {len(html)}，formhash 出现 {hits} 次，首处上下文：…{snippet}…"


# -- 回帖结果判定 -----------------------------------------------------------

#: 站点**明确拒绝**回帖时返回的错误页固定措辞（NexusPHP ``take_reply``）。
#: 只列足够专一的词：像「登录」「错误」这种满页都有的词会把成功页也判成失败。
REPLY_REJECT_MARKERS: tuple[str, ...] = (
    "来路不明",
    "formhash",
    "两次发表",
    "重复发表",
    "灌水",
    "禁止回复",
    "帖子已被锁定",
    "主题已被锁定",
    "已被锁定",
    "无法回复",
    "没有权限",
    "权限不足",
    "登录后才能",
    "对不起，您",
)

#: 回帖失败时最常见的原因就是「正文被塞回编辑框」——站点把表单重新渲染了一遍
#: 并保留用户输入（校验没过），这时候正文其实**出现在页面里**，但那是编辑框，
#: 不是新楼层。判定时必须把 textarea 里的内容排除，否则会误判成功。
_TEXTAREA_RE = re.compile(r"<textarea[^>]*>.*?</textarea>", re.I | re.S)


def response_text(resp: Any) -> str:
    """兼容 ``Response`` 与纯字符串。"""
    if resp is None:
        return ""
    text = getattr(resp, "text", None)
    return text if isinstance(text, str) else str(resp)


def strip_textareas(html: str) -> str:
    """把所有 ``<textarea>`` 整段去掉，只留正文区域的 HTML。"""
    if not html:
        return ""
    return _TEXTAREA_RE.sub(" ", html)


def reply_digest(text: str, *, limit: int = 300, message: str = "") -> str:
    """把一次回帖响应压成**一行能读懂的证据**。

    2026-12-05 的教训：只看「有没有报错」永远查不出「静默吞掉」。所以这里
    强制记录四件事——HTTP 落点由调用方补，正文里再加：页面长度、是否仍是
    登录/表单页、正文有没有回显、去掉标签后的开头文字（站点原话就在里面）。
    """
    if not text:
        return "响应为空"
    plain = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.I | re.S)
    plain = re.sub(r"<style[^>]*>.*?</style>", " ", plain, flags=re.I | re.S)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = html_unescape(plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    flags: list[str] = [f"长度 {len(text)}"]
    if re.search(r'<form[^>]+action\s*=\s*["\']?[^"\'>]*action=post', text, re.I):
        flags.append("仍是回复表单页")
    if re.search(r"(?i)(takelogin|login\.php)", text):
        flags.append("出现登录页痕迹")
    body = (message or "").strip()
    if body:
        flags.append("正文回显" if body in text else "正文未回显")
        if body in strip_textareas(text):
            flags.append("正文在正文区")
        elif body in text:
            flags.append("正文只在编辑框")
    snippet = plain[:limit]
    return "；".join(flags) + f"；正文开头…{snippet}…"


def reply_result(resp: Any, message: str = "") -> tuple[bool, str]:
    """判一次回帖到底成没成，返回 ``(是否成功, 给日志的一句话)``。

    为什么要判：``urllib`` 拿到 200 不代表下注成功。2026-12-05 就吃过一次——
    往 ``?action=reply`` 提交，站点把**表单页**原样吐回来，没有半个错字，
    插件于是记成「已下注」，可帖子里根本没多出一条回复。

    判定标准是**正向确认**：回复正文必须出现在返回页的**正文区**里（NexusPHP
    成功提交后会跳到帖子页，新楼层就在其中）。只出现在 ``<textarea>`` 里不算，
    那是校验没过、表单被重新渲染并回填了输入。
    """
    text = response_text(resp)
    if not text:
        return False, "站点返回空响应"
    for marker in REPLY_REJECT_MARKERS:
        if marker in text:
            pos = text.find(marker)
            snippet = re.sub(r"\s+", " ", text[max(0, pos - 80): pos + 120])
            return False, f"站点拒绝（命中「{marker}」）：…{snippet}…"
    body = (message or "").strip()
    if body and body in strip_textareas(text):
        return True, "返回页正文区已出现本次回复"
    if body and body in text:
        return False, f"未确认：正文只出现在编辑框里（疑似校验未过）；{reply_digest(text, message=body)}"
    # 没回显正文：可能是被静默吞掉（提交目标/字段不对），也可能是页面做了转义。
    # 两种都不许记账，只留证据。
    return False, f"未确认：{reply_digest(text, message=body)}"


#: 回帖被拒里「**这一帖本身不可回**」的措辞——开奖即锁帖、或被版主/权限关闭。
#: 这类失败与网络/解析无关：**换一个开放帖就能继续**，也不该计入连续失败与停盘。
#: 只收足够专一的词，避免把「没有权限查看附件」之类无关提示也算进来。
THREAD_UNAVAILABLE_MARKERS: tuple[str, ...] = (
    "主题已被锁定",
    "帖子已被锁定",
    "已被锁定",
    "禁止回复",
    "无法回复",
    "不能回复",
    "没有权限",
    "权限不足",
    "无权回复",
    "登录后才能",
)


def is_thread_unavailable(verdict: str) -> bool:
    """判断一次回帖失败是否属于「帖子本身不可回（锁定/无权）」而非网络/解析故障。"""
    text = str(verdict or "")
    return any(marker in text for marker in THREAD_UNAVAILABLE_MARKERS)


# -- 页面探针 ---------------------------------------------------------------


def page_probe_hint(html: str, *, keyword: str = "下注", limit: int = 220) -> str:
    """一条日志说清「这一页到底有什么可用的东西」。

    用途：站点把下注做成按钮面板（``下注大/小/顺子/豹子``）时，光看
    「有没有 formhash」不足以判断该往哪个接口提交。这条把同时有用的几件事
    挤进一行：长度、令牌、``<form>`` 的 action、外部脚本、关键词出现次数、
    以及关键词首处上下文。全部基于**已经抓到的页面**，不额外发请求。
    """
    if not html:
        return "响应为空"
    parts: list[str] = [f"长度 {len(html)}", formhash_hint(html)]
    forms = re.findall(r"<form[^>]{0,200}?>", html, re.I)
    if forms:
        parts.append("表单 " + " ‖ ".join(re.sub(r"\s+", " ", f) for f in forms[:3]))
    scripts = re.findall(r"<script[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']", html, re.I)
    if scripts:
        parts.append("脚本 " + " ".join(scripts[:4]))
    counts = []
    for word in (keyword, "bet", "ajax", "topicid="):
        hit = html.count(word)
        if hit:
            counts.append(f"「{word}」×{hit}")
    if counts:
        parts.append(" ".join(counts))
    # 表单字段名：判断「这一页能不能直接提交」，以及令牌字段到底叫什么
    inputs = re.findall(r"<input[^>]{0,200}?>", html, re.I)
    if inputs:
        names = []
        for tag in inputs[:8]:
            match = re.search(r"name\s*=\s*[\"']?([\w\-.\[\]]+)", tag, re.I)
            names.append(match.group(1) if match else "?")
        parts.append("input名 " + "/".join(names))
    if re.search(r"<textarea", html, re.I):
        parts.append("有 textarea")
    for word in ("form_hash", "csrf", "token", "hash"):
        hit = len(re.findall(word, html, re.I))
        if word == "hash":
            hit -= len(re.findall("formhash", html, re.I)) + len(
                re.findall("form_hash", html, re.I)
            )
        if hit > 0:
            parts.append(f"{word}×{hit}")
    pos = html.find(keyword)
    if pos >= 0:
        snippet = re.sub(r"\s+", " ", html[max(0, pos - limit // 2): pos + limit])
        parts.append(f"「{keyword}」处…{snippet}…")
    return "；".join(parts)


def compose_form_hint(html: str, limit: int = 700) -> str:
    """把站点原生回复表单 ``<form id="compose">`` 整段抠出来（截断）。

    这是「浏览器到底提交了什么」的唯一权威来源：只有把这一段的 hidden
    字段全看见，才能确定我们的 payload 是不是少了字段，而不是靠猜。
    """
    if not html:
        return "响应为空"
    match = re.search(r"<form[^>]*\bid\s*=\s*[\"']?compose[\"']?[^>]*>", html, re.I)
    if not match:
        return "页面里没有 id=compose 的表单"
    start = match.start()
    end = html.lower().find("</form>", start)
    block = html[start: end + 7 if end > 0 else start + limit]
    block = re.sub(r"\s+", " ", block).strip()
    if len(block) > limit:
        block = block[:limit] + "…"
    return f"compose 表单 {block}"


__all__ = [
    "AuthError",
    "compose_form_hint",
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_INTERVAL",
    "DEFAULT_MAX_RETRY",
    "DEFAULT_MIN_INTERVAL",
    "DEFAULT_TIMEOUT",
    "FORMHASH_PATTERN",
    "FORMHASH_PATTERNS",
    "find_formhash",
    "formhash_hint",
    "is_thread_unavailable",
    "NetworkError",
    "page_probe_hint",
    "QuotaExceeded",
    "Response",
    "ResponseError",
    "reply_digest",
    "reply_result",
    "response_text",
    "SkyClient",
    "strip_textareas",
    "THREAD_UNAVAILABLE_MARKERS",
    "Throttle",
    "find_formhash",
    "mask",
    "mask_mapping",
]

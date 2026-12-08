"""持久化与幂等层。

这一层只做三件事，且每件都必须能在进程崩溃后自愈：

1. **原子落盘**：``state.json`` 永远要么是旧内容、要么是新内容，
   不存在"写了一半"的中间态。做法是写临时文件 → ``os.replace``。
2. **tid 幂等**：一个帖子只要被标记为 ``submitted``，就**永久**不再回复。
   重复回复同一帖 = 重复扣钱，这是本插件最不能犯的错。
3. **当日风控计数**：按 ``Asia/Shanghai`` 的零点切日，
   而不是按 UTC 或服务器本地时区——否则"当日止损"会在错误的时间点重置。

设计约束
--------
- 不导入宿主模块，只吃一个 ``data_dir`` 路径，因此可脱离 MoviePilot 单测。
- 文件读写全部包在 ``threading.RLock`` 里。宿主可能同时从定时服务和
  API 线程调用，没有锁的读-改-写会丢更新。
- 数据格式带 ``version`` 字段。将来改结构时靠它做迁移，不靠猜。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

#: 北京时间。固定 UTC+8，不用 zoneinfo，避免 Windows 上缺 tzdata 时炸掉。
CN_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

#: 当前数据格式版本
STATE_VERSION = 1

#: 保留的历史开奖局数（用于遗漏统计，够 300 局的窗口 + 余量）
MAX_HISTORY = 800

#: 保留的帖子状态条数（防止 state.json 无限膨胀）
MAX_THREADS = 600

#: ``ST_FAILED`` 帖子的保留上限。解析失败的帖子只用于暴露问题、排查故障，
#: 不承担任何账务事实，因此无需永久保留；长期运行若不设上限，失败帖会随
#: 时间无界增长、把 ``state.json`` 撑爆。注意 ``ST_SUBMITTED``（已下注待
#: 结算）**永不裁剪**，那是幂等与金融安全的底线。
MAX_FAILED_THREADS = 200

#: 下注/结算流水保留条数。流水是「今日/本周/本月/年度」战绩的唯一可靠来源
#: （threads 会被裁剪、day 只存当天），按每天几十笔算，5000 条足够追溯一年。
MAX_LEDGER = 5000

#: 帖子状态机。只能单向推进，不可回退。
ST_SEEN = "seen"          # 列表页发现了 tid，尚未抓详情
ST_PARSED = "parsed"      # 详情页已解析出点数
ST_SUBMITTED = "submitted"  # 已回复下注，等开奖
ST_SETTLED = "settled"    # 已拿到机器人结算
ST_FAILED = "failed"      # 解析连续失败，已放弃

#: 允许"已提交"之后再进入的状态（只允许结算）
_SETTLE_ALLOWED = (ST_SUBMITTED,)


def today_str(now: datetime | None = None) -> str:
    """返回北京时间下的日期字符串 ``YYYY-MM-DD``。"""
    moment = now.astimezone(CN_TZ) if now else datetime.now(CN_TZ)
    return moment.strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _empty_day() -> dict[str, Any]:
    return {
        "date": "",
        "bets": 0,
        "staked": 0,
        "wins": 0,
        "losses": 0,
        "profit": 0,
        "requests": 0,
        "errors": 0,
        "halted": False,
        "halt_reason": "",
    }


def default_state() -> dict[str, Any]:
    """全新状态。"""
    return {
        "version": STATE_VERSION,
        "updated_at": "",
        "day": _empty_day(),
        "totals": {"bets": 0, "staked": 0, "wins": 0, "losses": 0, "profit": 0},
        "threads": {},
        "history": [],
        "ledger": [],
        "profile": {},
        "parse_failures": 0,
        "consecutive_failures": 0,
        "last_error": "",
        "last_run_at": "",
    }


class Store:
    """``state.json`` 的读写门面。

    Args:
        data_dir: 数据目录。调用方传 ``self.get_data_path()``。
        filename: 状态文件名，默认 ``state.json``。
    """

    def __init__(self, data_dir: str | os.PathLike[str], filename: str = "state.json") -> None:
        self._dir = Path(data_dir)
        self._path = self._dir / filename
        self._lock = threading.RLock()
        self._state: dict[str, Any] = default_state()
        self._loaded = False
        # 周期战绩缓存：``period_stats()`` 每次要把整条流水按四个周期分桶重算，
        # 而 ``check_risk``（每轮多次）与页面渲染都会调用它。用「流水版本号 +
        # 今日日期」做失效键：任何改动 ledger 的写操作都递增版本号并清空缓存，
        # 因此缓存永不过期、也不会把旧账算进来。
        self._ledger_version = 0
        self._period_stats_cache: tuple[Any, ...] | None = None

    # -- 基础 ---------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, Any]:
        """从磁盘读入状态。文件缺失或损坏时**回退到空状态**并记录原因。

        注意：损坏时不是抛异常中断整个插件，而是重建。
        数据丢了可以再抓，插件起不来就彻底不能用了。
        """
        with self._lock:
            if self._loaded:
                return self._state
            state = default_state()
            if self._path.exists():
                try:
                    raw = self._path.read_text(encoding="utf-8")
                    data = json.loads(raw) if raw.strip() else {}
                    if isinstance(data, dict):
                        state = self._migrate(data)
                    else:
                        state["last_error"] = "state.json 顶层不是对象，已重建"
                except (OSError, ValueError) as exc:
                    state["last_error"] = f"state.json 读取失败，已重建：{exc}"
            self._state = state
            self._loaded = True
            self._invalidate_ledger_cache()
            return self._state

    def _invalidate_ledger_cache(self) -> None:
        """流水发生任何变化后调用：递增版本号并丢弃周期战绩缓存。

        调用方必须已持有 ``self._lock``（本类所有写路径都在锁内）。
        """
        self._ledger_version += 1
        self._period_stats_cache = None

    def _migrate(self, data: dict[str, Any]) -> dict[str, Any]:
        """把磁盘上的旧结构补成当前结构。缺字段一律补默认值，不猜内容。"""
        state = default_state()
        state.update({k: v for k, v in data.items() if k in state})
        # 嵌套结构逐层补齐，避免老文件缺键导致 KeyError
        day = _empty_day()
        if isinstance(data.get("day"), dict):
            day.update({k: v for k, v in data["day"].items() if k in day})
        state["day"] = day

        totals = default_state()["totals"]
        if isinstance(data.get("totals"), dict):
            totals.update({k: v for k, v in data["totals"].items() if k in totals})
        state["totals"] = totals

        if not isinstance(state.get("threads"), dict):
            state["threads"] = {}
        if not isinstance(state.get("history"), list):
            state["history"] = []
        if not isinstance(state.get("ledger"), list):
            state["ledger"] = []
        if not isinstance(state.get("profile"), dict):
            state["profile"] = {}
        state["version"] = STATE_VERSION
        return state

    def save(self) -> None:
        """原子写盘：临时文件 + ``os.replace``。

        ``os.replace`` 在同一文件系统内是原子的（POSIX 与 Windows 皆然），
        因此读者永远看不到半截文件。临时文件写在**同目录**，
        跨目录 rename 可能退化成复制，就不再原子了。
        """
        with self._lock:
            self._state["updated_at"] = _now_iso()
            payload = json.dumps(self._state, ensure_ascii=False, indent=2)
            self._dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".state.", suffix=".tmp", dir=str(self._dir)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
                    fp.write(payload)
                    fp.flush()
                    os.fsync(fp.fileno())
                os.replace(tmp_name, self._path)
            except BaseException:
                # 写失败必须清掉临时文件，否则数据目录会堆满 .state.*.tmp
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    # -- 日期滚动 -----------------------------------------------------------

    def roll_day(self, now: datetime | None = None) -> bool:
        """跨日则重置当日计数。返回是否发生了重置。"""
        with self._lock:
            today = today_str(now)
            if self._state["day"].get("date") == today:
                return False
            self._state["day"] = _empty_day()
            self._state["day"]["date"] = today
            return True

    # -- 帖子状态 -----------------------------------------------------------

    def get_thread(self, tid: int) -> dict[str, Any] | None:
        with self._lock:
            return self._state["threads"].get(str(tid))

    def thread_status(self, tid: int) -> str | None:
        item = self.get_thread(tid)
        return item.get("status") if item else None

    def is_settled_or_submitted(self, tid: int) -> bool:
        """是否已处理过（已下注或已结算）。用于列表页快速过滤。"""
        return self.thread_status(tid) in (ST_SUBMITTED, ST_SETTLED)

    def mark_bet_blocked(
        self, tid: int, reason: str = "", forumid: int | None = None
    ) -> dict[str, Any]:
        """把某帖标记为「不可再作为下注目标」（开奖即锁帖 / 无权回复等）。

        与 ``ST_FAILED`` 的区别：``ST_FAILED`` 表示**解析失败**，会被 24h 自愈
        重新解析；而帖子被锁定/无权是**确定不可回帖**的，标记后应长期跳过。
        这里只打 ``bet_blocked`` 标记、**不动 status**，因此完全不影响开奖采集
        与结算（历史帖照常抓、照常结算），只在选下注目标时被过滤掉。

        标记是**幂等**的：重复标记只刷新时间与原因。
        """
        with self._lock:
            key = str(tid)
            item = self._state["threads"].get(key) or {
                "tid": int(tid),
                "created_at": _now_iso(),
            }
            item["bet_blocked"] = True
            item["bet_block_reason"] = str(reason or "")[:200]
            item["bet_blocked_at"] = _now_iso()
            if forumid:
                item["forumid"] = int(forumid)
            item["updated_at"] = _now_iso()
            self._state["threads"][key] = item
            return dict(item)

    def is_bet_blocked(self, tid: int) -> bool:
        """该帖是否已被标记为不可回帖（锁定/无权）。"""
        with self._lock:
            item = self._state["threads"].get(str(tid)) or {}
            return bool(item.get("bet_blocked"))

    def clear_error(self) -> None:
        """清掉已恢复的过期错误提示（**不**触碰 ``consecutive_failures`` 计数）。

        用途：一次新的成功下注 / 一轮无新增失败，说明此前那条 ``last_error``
        （如「回帖被拒·主题已被锁定」）已经恢复，不应继续挂在面板上误导用户。
        """
        with self._lock:
            self._state["last_error"] = ""

    def reset_stale_failed(
        self, hours: int = 24, now: datetime | None = None
    ) -> list[int]:
        """把「解析失败已久」的帖子重置为未处理，允许后续轮次重新解析。

        站点偶发的半截页面 / 限流空页会把帖子误标成 ``ST_FAILED`` 永久拉黑，
        导致开奖后再也不抓、漏掉整局。这里给失败帖一个自愈窗口：``ST_FAILED``
        且最后一次尝试（``updated_at``，退回 ``created_at``/``bet_at``）距今超过
        ``hours`` 小时的，把状态清空（``status=None``），``thread_status`` 随之为
        ``None``，下一轮列表发现后会重新进入解析流程。

        Returns:
            被重置的 tid 列表（便于上层记日志）。
        """
        moment = now or datetime.now(CN_TZ)
        threshold = moment - timedelta(hours=max(0, int(hours)))
        reset: list[int] = []
        with self._lock:
            for key, item in list(self._state["threads"].items()):
                if item.get("status") != ST_FAILED:
                    continue
                raw_ts = (
                    item.get("updated_at")
                    or item.get("created_at")
                    or item.get("bet_at")
                    or ""
                )
                try:
                    ts = datetime.fromisoformat(str(raw_ts))
                except (TypeError, ValueError):
                    # 时间戳缺失/损坏：保守起见也重置，让它重新试一次。
                    ts = None
                if ts is not None:
                    # 兼容历史数据里不带时区的时间戳，统一按本机时区比较，
                    # 避免 offset-naive 与 offset-aware 比较抛 TypeError。
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=CN_TZ)
                    if ts > threshold:
                        continue
                item.pop("status", None)
                item.pop("parse_error", None)
                item["updated_at"] = _now_iso()
                self._state["threads"][key] = item
                try:
                    reset.append(int(item.get("tid") or key))
                except (TypeError, ValueError):
                    continue
        return reset

    def upsert_thread(self, tid: int, **fields: Any) -> dict[str, Any]:
        """写入/更新一个帖子的状态。

        状态推进是**单向**的：``submitted`` 之后只接受 ``settled``，
        任何试图把 ``submitted`` 改回 ``seen``/``parsed`` 的调用都会被忽略并记录。
        这是幂等的最后一道闸门。
        """
        with self._lock:
            key = str(tid)
            item = self._state["threads"].get(key) or {"tid": int(tid), "created_at": _now_iso()}
            current = item.get("status")
            new_status = fields.get("status")
            if (
                current == ST_SUBMITTED
                and new_status is not None
                and new_status != ST_SETTLED
            ):
                # 拒绝回退：已下注的帖子不允许被重新处理
                item["rejected_status"] = new_status
                item["rejected_at"] = _now_iso()
                self._state["threads"][key] = item
                return item
            item.update(fields)
            item["updated_at"] = _now_iso()
            self._state["threads"][key] = item
            self._trim_threads()
            return item

    def _trim_threads(self) -> None:
        """只保留最近的 ``MAX_THREADS`` 条，按 updated_at 排序；另对失败帖单独设上限。

        ``submitted`` 但未结算的帖子**永不裁剪**——丢了它就等于丢了幂等保护，
        可能导致重复下注。``failed`` 帖只用于暴露解析问题，保留最近
        ``MAX_FAILED_THREADS`` 条即可，防止长期运行把 ``state.json`` 撑爆。

        性能：先按长度快速判断是否需要动手——绝大多数轮次里帖子总量远未触顶，
        直接返回，避免每次都做一次全量排序（``record_bet`` / ``record_settle``
        每次都会走到这里）。
        """
        threads = self._state["threads"]
        failed_count = sum(1 for v in threads.values() if v.get("status") == ST_FAILED)
        if len(threads) <= MAX_THREADS and failed_count <= MAX_FAILED_THREADS:
            return
        # 先裁剪「解析失败」帖：按 updated_at 保留最近 MAX_FAILED_THREADS 条。
        if failed_count > MAX_FAILED_THREADS:
            failed = [
                (k, v)
                for k, v in threads.items()
                if v.get("status") == ST_FAILED
            ]
            failed.sort(key=lambda kv: str(kv[1].get("updated_at") or ""), reverse=True)
            for k, _v in failed[MAX_FAILED_THREADS:]:
                threads.pop(k, None)
        if len(threads) <= MAX_THREADS:
            return
        # 总量超限：已提交（金融安全）与被保留的失败帖都不裁，其余按时间保留。
        pinned = {
            k: v
            for k, v in threads.items()
            if v.get("status") in (ST_SUBMITTED, ST_FAILED)
        }
        rest = {k: v for k, v in threads.items() if k not in pinned}
        ordered = sorted(
            rest.items(),
            key=lambda kv: str(kv[1].get("updated_at") or ""),
            reverse=True,
        )
        keep = dict(ordered[: max(0, MAX_THREADS - len(pinned))])
        keep.update(pinned)
        self._state["threads"] = keep

    def pending_settle(self, include_give_up: bool = False) -> list[dict[str, Any]]:
        """已下注但未结算的帖子，用于轮询开奖。

        排序规则：**新下的注优先**（按 ``bet_at`` 倒序）。

        旧写法按插入顺序返回（最老的在最前），一旦最早那批下注所在的帖子
        再也抓不到开奖楼层，每轮只在它们身上超时、永远轮不到新注，战绩就
        永远停在 0。改成「新的优先」，保证新注能及时结算；已标记
        ``settle_give_up``（多次失败/账龄过长放弃）的注默认不再返回，避免
        永久霸占每轮有限的结算批次。

        Args:
            include_give_up: 为 True 时连「已放弃网络轮询」的注也返回。
                给「按开奖结果离线结算」用——那条路不发请求、不占网络预算，
                只有把它也覆盖到，早先被判放弃的积压注才不会永远停在待开奖。
        """
        with self._lock:
            items = [
                dict(v)
                for v in self._state["threads"].values()
                if v.get("status") == ST_SUBMITTED
                and not v.get("settle_void")
                and (include_give_up or not v.get("settle_give_up"))
            ]
            items.sort(
                key=lambda v: str(
                    v.get("bet_at") or v.get("updated_at") or v.get("created_at") or ""
                ),
                reverse=True,
            )
            return items

    def record_settle_void(self, tid: int, reason: str = "") -> bool:
        """把一笔注标记为「缺开奖数据、无法结算」。

        什么时候会出现：插件停盘/站点抽风那几个小时没采集到开奖，而恰好那几轮
        下过注。这笔注的开奖结果在历史里根本不存在，再怎么等也等不到——继续挂在
        「待开奖」里只会让页面的待开奖数永远清不掉，看起来像又出 bug。

        注意：这里**不写流水、不改盈亏**，只是把它从「待结算」里摘出来并记个原因，
        页面上单独显示为「无法结算 N 笔」，保持账目诚实。

        Returns:
            是否成功标记。
        """
        with self._lock:
            item = self._state["threads"].get(str(tid))
            if not item or item.get("status") != ST_SUBMITTED:
                return False
            item["settle_void"] = True
            item["settle_void_reason"] = str(reason or "缺开奖数据")
            item["settle_void_at"] = _now_iso()
            item["updated_at"] = _now_iso()
            return True

    def record_settle_attempt(
        self, tid: int, limit: int = 20, max_age_hours: float = 12.0
    ) -> bool:
        """记录一次结算尝试；达到尝试上限或账龄过长则标记「放弃结算」。

        Args:
            tid: 帖子 id。
            limit: 最多尝试多少次后放弃。
            max_age_hours: 该笔下注超过多少小时仍未结算就放弃（开奖早已发生、
                帖子早已锁定，再抓也是白发请求，不如让位给新注）。

        Returns:
            是否本次触发了放弃（True 表示以后不再尝试这个 tid）。

        说明：新下的注要等开奖（十几分钟内），这段时间反复抓不到结算是正常的，
        不能因此放弃，所以「账龄」判据只会淘汰隔了十几小时还结算不了的老注。
        """
        with self._lock:
            key = str(tid)
            item = self._state["threads"].get(key)
            if not item:
                return False
            n = int(item.get("settle_attempts") or 0) + 1
            item["settle_attempts"] = n
            item["settle_last_try"] = _now_iso()
            item["updated_at"] = _now_iso()
            give_up = n >= max(1, int(limit))
            if not give_up:
                bet_at = item.get("bet_at") or item.get("created_at")
                if bet_at:
                    try:
                        dt = datetime.fromisoformat(str(bet_at))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=CN_TZ)
                        age_hours = (datetime.now(CN_TZ) - dt).total_seconds() / 3600.0
                        if age_hours >= float(max_age_hours):
                            give_up = True
                    except (ValueError, TypeError):
                        pass
            if give_up:
                item["settle_give_up"] = True
            self._state["threads"][key] = item
            return give_up

    # -- 历史开奖 -----------------------------------------------------------

    def add_history(self, tid: int, roll: Iterable[int], play: str, **extra: Any) -> bool:
        """追加一条开奖记录（**插入到最前**，保持"最新在前"的约定）。

        同一 ``tid`` 只记一次；重复调用返回 ``False``。
        """
        with self._lock:
            for row in self._state["history"]:
                if int(row.get("tid", -1)) == int(tid):
                    return False
            entry = {
                "tid": int(tid),
                "roll": [int(x) for x in roll],
                "play": play,
                "ts": _now_iso(),
            }
            entry.update(extra)
            self._state["history"].insert(0, entry)
            if len(self._state["history"]) > MAX_HISTORY:
                del self._state["history"][MAX_HISTORY:]
            return True

    def history(self) -> list[dict[str, Any]]:
        """返回历史开奖副本，**按开奖时间倒序**（最新在前）。

        为什么不直接返回存储顺序：``history`` 是按「扫描到该帖的先后」插入的，
        而扫描是**随机打乱**的（降低被识别为脚本），所以存储顺序 ≠ 时间顺序，
        页面「逐把开奖结果」会出现「13:01 排在 13:12 前面」这种错乱；更严重的
        是 ``strategy.compute_stats`` 依赖「最新在前」来算遗漏（current_miss），
        顺序一乱，遗漏/命中率都会算错。这里统一按 ``at``（开奖时间，缺失时退
        回 ``ts`` 采集时间）倒序返回，一处修正、所有调用方受益。
        """
        with self._lock:
            rows = [dict(r) for r in self._state["history"]]
        far = datetime.min.replace(tzinfo=CN_TZ)

        def _key(row: dict[str, Any]) -> datetime:
            return (
                self._parse_ts(row.get("at") or row.get("time") or row.get("ts") or "")
                or far
            )

        rows.sort(key=_key, reverse=True)
        return rows

    # -- 计数与风控 ---------------------------------------------------------

    def record_request(self, count: int = 1) -> None:
        with self._lock:
            self._state["day"]["requests"] += count

    def record_error(self, message: str = "") -> None:
        with self._lock:
            self._state["day"]["errors"] += 1
            self._state["consecutive_failures"] += 1
            if message:
                self._state["last_error"] = message[:500]

    def reset_failures(self) -> None:
        with self._lock:
            self._state["consecutive_failures"] = 0

    def record_bet(self, tid: int, play: str, amount: int, bet_text: str = "") -> None:
        """记一笔已提交的下注。**必须在提交成功后调用**，不能在提交前。

        Args:
            tid: 帖子 id。
            play: 玩法（``豹子`` / ``顺子`` / ``大`` / ``小``）。
            amount: 投入魔力。
            bet_text: 实际发出去的回复原文（如 ``豹子 602``）。结算要靠它在
                帖子页里定位**我们那一楼**，所以必须原样存下来——按
                ``play + amount`` 重建的字符串一旦和用户输入的大小写/空格不一致，
                就会永远定位不到楼层，账面盈亏永远是 0。
        """
        with self._lock:
            day = self._state["day"]
            day["bets"] += 1
            day["staked"] += int(amount)
            totals = self._state["totals"]
            totals["bets"] += 1
            totals["staked"] += int(amount)
            self._append_ledger({"kind": "bet", "tid": int(tid), "play": play, "amount": int(amount)})
            self.upsert_thread(
                tid,
                status=ST_SUBMITTED,
                play=play,
                bet=int(amount),
                bet_text=str(bet_text or ""),
                bet_at=_now_iso(),
            )

    def record_settle(
        self, tid: int, result: str, amount: int, when: str | None = None
    ) -> None:
        """记一笔结算。``result`` 为 ``win``/``lose``，``amount`` 为净盈亏（带符号）。

        Args:
            when: 这笔输赢应归属的时间，通常是**开奖时间**。周期战绩（今日/本周）
                是按流水 ``ts`` 分桶的，如果这里不传、一律用「此刻」，那么在补齐
                积压注时会把好几天前的输赢全堆到今天，出现「今日 14 笔却亏 2.9 万」
                这种自相矛盾的显示。传开奖时间才能让数字对得上账。

        幂等保护：若该 tid 已是 ``ST_SETTLED``，说明这笔注已经结算过，直接
        打印日志并返回，**绝不**再次累加盈亏。否则离线结算 / 网络结算 / 轮末
        结算若对同一 TID 各跑一次，同一笔输赢会被重复记进 totals、流水与 day，
        造成账面翻倍。
        """
        with self._lock:
            # 结算幂等：已结算过的 TID 直接跳过，防止重复累加盈亏。
            existing = self._state["threads"].get(str(tid)) or {}
            if existing.get("status") == ST_SETTLED:
                print(
                    f"[sbzbjz.store] tid={tid} 已结算（{existing.get('settle')} "
                    f"{existing.get('settle_amount')}），跳过重复结算"
                )
                return
            stamp = str(when or _now_iso())
            day = self._state["day"]
            totals = self._state["totals"]
            # 只有归属「今天」的结算才计入 day 块（今日盈亏/胜负）。补结算往日
            # 积压注时若也写进 day，就会出现「今日 14 笔却输 55 笔、亏 3 万」这种
            # 自相矛盾，并让「今日止损」被往日旧账错误触发、当天再也下不了注。
            # totals 与流水照常累计（它们本就不分日）。
            day_date = str(day.get("date") or "")
            belongs_today = (not day_date) or stamp[:10] == day_date
            if result == "win":
                totals["wins"] += 1
                if belongs_today:
                    day["wins"] += 1
            else:
                totals["losses"] += 1
                if belongs_today:
                    day["losses"] += 1
            totals["profit"] += int(amount)
            if belongs_today:
                day["profit"] += int(amount)
            self._append_ledger(
                {
                    "kind": "settle",
                    "tid": int(tid),
                    "result": result,
                    "amount": int(amount),
                    "ts": stamp,
                }
            )
            self.upsert_thread(
                tid,
                status=ST_SETTLED,
                settle=result,
                settle_amount=int(amount),
                settled_at=stamp,
            )

    def restamp_settle_ledger(self) -> int:
        """把「结算流水」的归属时间改回该笔注的下注时间。

        背景：0.2.36 之前结算流水一律写「此刻」，所以补结算几天前的积压注时，
        那几天的亏损全堆到了今天，页面上出现「今日 14 笔却亏 2.9 万」这种对不上
        账的显示。这个方法按 tid 找回每笔注的 ``bet_at`` 重新打时间戳，把历史
        流水一次性修正过来；已正确的时间戳会被跳过（幂等）。

        Returns:
            实际修正的条数。
        """
        with self._lock:
            threads = self._state.get("threads") or {}
            fixed = 0
            for entry in self._state.get("ledger") or []:
                if entry.get("kind") != "settle":
                    continue
                try:
                    tid = int(entry.get("tid") or 0)
                except (TypeError, ValueError):
                    continue
                if tid <= 0 or entry.get("restamped"):
                    continue
                item = threads.get(str(tid)) or {}
                bet_at = str(item.get("bet_at") or "")
                if not bet_at:
                    continue
                entry["ts"] = bet_at
                entry["restamped"] = True
                fixed += 1
            if fixed:
                # 时间戳被就地改写：周期分桶结果会变，缓存必须失效。
                self._invalidate_ledger_cache()
            return fixed

    def _append_ledger(self, entry: dict[str, Any]) -> None:
        """追加一条下注/结算流水（调用方必须已持有锁）。

        流水是周期战绩（今日/本周/本月/年度）的唯一可靠来源：``threads`` 会被
        :meth:`_trim_threads` 裁剪、``day`` 只存当天，都不能用于跨周期统计。
        """
        item = {"ts": _now_iso()}
        item.update(entry)
        self._state["ledger"].append(item)
        if len(self._state["ledger"]) > MAX_LEDGER:
            del self._state["ledger"][: len(self._state["ledger"]) - MAX_LEDGER]
        # 流水变了：周期战绩缓存必须失效（本方法恒在锁内被调用）。
        self._invalidate_ledger_cache()

    def halt_day(self, reason: str) -> None:
        """当日停止。次日 ``roll_day`` 时自动恢复。"""
        with self._lock:
            self._state["day"]["halted"] = True
            self._state["day"]["halt_reason"] = reason[:200]

    def clear_halt(self) -> None:
        """手动解除当日停止，并清零连续失败计数。

        停止标志是持久化的，且 ``halt_day`` 只在次日 ``roll_day`` 才自动恢复；
        修复了触发停盘的根因（旧版结算 bug）后，用户需要一个当天就能
        恢复的入口，否则要干等到跨日。这里一并把 ``consecutive_failures``
        归零，避免解除后立刻又被旧计数顶回停止态。
        """
        with self._lock:
            self._state["day"]["halted"] = False
            self._state["day"]["halt_reason"] = ""
            self._state["consecutive_failures"] = 0

    def auto_recover_halt(self) -> bool:
        """自动解除「连续失败」这类**软停盘**，返回是否发生了解除。

        设计动机：旧版把「连续失败」写进 ``day.halted``，且只在次日
        ``roll_day`` 才清；一旦触发，新版装好后也一直被「当日已停止」拦着，
        结算永远跑不起来。而「连续失败」大多是瞬时网络/解析抖动，不是
        需要人工介入的硬故障，应当能自动恢复。

        关键：停盘时 ``consecutive_failures`` 就是触发上限的残留值（如 5），
        停盘后每一轮都被 ``check_risk`` 在开头拦截、走不到 ``reset_failures``，
        所以它**永远不会自己归零**。因此这里不能要求「已归零才解除」（旧写法
        正是因此永远解不了，改了数版都无效），而是解除时**主动清零**。

        Cookie 失效 / 请求配额耗尽这类**硬故障**不在此列——它们的
        ``halt_reason`` 不含「连续失败」，这里不会动，仍需人工处理。
        """
        with self._lock:
            day = self._state["day"]
            if not day.get("halted"):
                return False
            reason = str(day.get("halt_reason") or "")
            if "连续失败" not in reason:
                return False
            # 软停盘：解除 + 清零失败计数，恢复下注与结算
            day["halted"] = False
            day["halt_reason"] = ""
            self._state["consecutive_failures"] = 0
            return True

    def day_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state["day"])

    def totals_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state["totals"])

    def check_risk(
        self,
        *,
        max_bets_per_day: int = 0,
        max_stake_per_day: int = 0,
        stop_loss: int = 0,
        take_profit: int = 0,
        max_requests_per_day: int = 0,
    ) -> tuple[bool, str]:
        """当日风控闸门。

        Returns:
            ``(allowed, reason)``。``allowed=False`` 时 ``reason`` 是给用户看的中文说明。

        阈值传 ``0`` 表示不限制。止损/止盈判断的是**当日净盈亏**：
        亏损达到 ``-stop_loss`` 或盈利达到 ``take_profit`` 即当日停手。
        """
        with self._lock:
            day = self._state["day"]
            if day.get("halted"):
                return False, f"当日已停止：{day.get('halt_reason') or '触发风控'}"
            if max_bets_per_day > 0 and day["bets"] >= max_bets_per_day:
                return False, f"当日下注次数已达上限 {max_bets_per_day} 笔"
            if max_stake_per_day > 0 and day["staked"] >= max_stake_per_day:
                return False, f"当日投入魔力已达上限 {max_stake_per_day} 点"
            if max_requests_per_day > 0 and day["requests"] >= max_requests_per_day:
                return False, f"当日请求数已达上限 {max_requests_per_day} 次"
            # 止损/止盈必须看「今日真实盈亏」——用流水按归日分桶的 period_stats，
            # 不能用 day["profit"]：day 块会被补结算的往日旧账污染（真机出现过
            # 「今日 14 笔却亏 30136」，把当日止损顶爆，导致当天再也下不了注）。
            today_profit = int(
                ((self.period_stats().get("today") or {}).get("profit")) or 0
            )
            if stop_loss > 0 and today_profit <= -abs(stop_loss):
                return False, f"当日亏损已达止损线 {-abs(stop_loss)} 魔力"
            if take_profit > 0 and today_profit >= abs(take_profit):
                return False, f"当日盈利已达止盈线 {abs(take_profit)} 魔力"
            return True, ""

    # -- 统计展示 -----------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        """页面用的状态快照。"""
        with self._lock:
            threads = self._state["threads"]
            by_status: dict[str, int] = {}
            for item in threads.values():
                key = str(item.get("status") or "unknown")
                by_status[key] = by_status.get(key, 0) + 1
            return {
                "day": dict(self._state["day"]),
                "totals": dict(self._state["totals"]),
                "history_size": len(self._state["history"]),
                "threads_total": len(threads),
                "threads_by_status": by_status,
                "pending_settle": len(self.pending_settle()),
                "unresolved": sum(
                    1
                    for item in threads.values()
                    if item.get("status") == ST_SUBMITTED and item.get("settle_void")
                ),
                "consecutive_failures": self._state["consecutive_failures"],
                "last_error": self._state["last_error"],
                "last_run_at": self._state["last_run_at"],
                "updated_at": self._state["updated_at"],
            }

    def touch_run(self) -> None:
        with self._lock:
            self._state["last_run_at"] = _now_iso()

    # -- 账户资料（用户名 / 魔力值）------------------------------------------

    def set_profile(self, username: str = "", magic: float | None = None, magic_text: str = "") -> None:
        """缓存最近一次抓到的用户名与魔力值（页面展示用，避免每次渲染都发请求）。"""
        with self._lock:
            self._state["profile"] = {
                "username": str(username or ""),
                "magic": magic,
                "magic_text": str(magic_text or ""),
                "updated_at": _now_iso(),
            }

    def profile(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state.get("profile") or {})

    # -- 周期战绩 -----------------------------------------------------------

    @staticmethod
    def _parse_ts(value: str) -> datetime | None:
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(str(value))
        except (ValueError, TypeError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        return dt

    def sync_day_from_ledger(self, now: datetime | None = None) -> None:
        """用今日流水重算 ``day`` 块的 bets/staked/wins/losses/profit。

        背景：0.2.38 之前 ``record_settle`` 会把补结算的**往日旧账**也写进 day，
        于是出现「今日 14 笔却输 55 笔、亏 3 万」，并把「今日止损」错误顶爆。
        修了写入侧后，历史已污染的数字不会自己变回来；这里以 ledger（按 ts 归属
        某日）为准重算一遍，幂等。``requests`` / ``errors`` / ``halted`` 等纯
        运行态字段保持不动（它们不在流水里）。
        """
        with self._lock:
            day = self._state["day"]
            date = str(day.get("date") or "") or today_str(now)
            bets = staked = wins = losses = profit = 0
            for entry in self._state.get("ledger") or []:
                ts = self._parse_ts(entry.get("ts") or "")
                if ts is None or ts.strftime("%Y-%m-%d") != date:
                    continue
                amount = int(entry.get("amount") or 0)
                kind = entry.get("kind")
                if kind == "bet":
                    bets += 1
                    staked += amount
                elif kind == "settle":
                    profit += amount
                    if entry.get("result") == "win":
                        wins += 1
                    else:
                        losses += 1
            day["bets"] = bets
            day["staked"] = staked
            day["wins"] = wins
            day["losses"] = losses
            day["profit"] = profit

    def period_stats(self, now: datetime | None = None) -> dict[str, Any]:
        """按 今日 / 本周(周一起) / 本月 / 年度 汇总下注数与盈亏。

        数据来自 append-only 的 ``ledger``：``bet`` 计下注笔数与投入，
        ``settle`` 计已结算盈亏与输赢笔数。跨周期统计只信流水，
        不受 ``threads`` 裁剪影响。

        另返回 ``pending``：该周期内**已下注但还没结算**的笔数。它必须
        显式暴露出来——否则「12 笔、盈亏 +0、赢 0 输 0」看起来像是数据在糊弄人，
        实际是这 12 笔都还没开奖结算。

        性能：结果按「流水版本号 + 当日日期」缓存。``check_risk`` 每轮要调它
        好几次、页面渲染也会调，而全量分桶在流水积累到几千条后并不便宜。
        返回给调用方的是**深拷贝**，避免调用方就地改动返回值污染缓存。
        """
        moment = now.astimezone(CN_TZ) if now else datetime.now(CN_TZ)
        today_key = today_str(moment)
        with self._lock:
            cache = self._period_stats_cache
            if (
                cache is not None
                and cache[0] == self._ledger_version
                and cache[1] == today_key
            ):
                # 命中：返回深拷贝，调用方随便改都不影响缓存。
                return copy.deepcopy(cache[2])
            ledger = list(self._state.get("ledger") or [])
            version = self._ledger_version
        day0 = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        starts = {
            "today": day0,
            "week": day0 - timedelta(days=day0.weekday()),
            "month": day0.replace(day=1),
            "year": day0.replace(month=1, day=1),
        }
        buckets: dict[str, dict[str, int]] = {
            key: {"bets": 0, "staked": 0, "wins": 0, "losses": 0, "profit": 0, "pending": 0}
            for key in starts
        }
        # 待结算按**笔**算，不按 tid 去重：一笔记一笔，结算一笔记一笔，
        # 差值为负就夹到 0（跨周期结算会出现「今天结算的昨天那笔」）。
        # 早先按 tid 集合算，12 笔下注里若有重复 tid 会显示成 8 笔，数字对不上账。
        pending_count: dict[str, int] = {key: 0 for key in starts}
        for entry in ledger:
            ts = self._parse_ts(entry.get("ts") or "")
            if ts is None:
                continue
            kind = entry.get("kind")
            amount = int(entry.get("amount") or 0)
            for key, start in starts.items():
                if ts < start:
                    continue
                bucket = buckets[key]
                if kind == "bet":
                    bucket["bets"] += 1
                    bucket["staked"] += amount
                    pending_count[key] += 1
                elif kind == "settle":
                    bucket["profit"] += amount
                    if entry.get("result") == "win":
                        bucket["wins"] += 1
                    else:
                        bucket["losses"] += 1
                    pending_count[key] = max(0, pending_count[key] - 1)
        for key in starts:
            buckets[key]["pending"] = pending_count[key]
        with self._lock:
            # 只有在计算期间流水没变时才缓存，避免把过期结果写回缓存。
            if self._ledger_version == version:
                self._period_stats_cache = (version, today_key, buckets)
        return copy.deepcopy(buckets)


__all__ = [
    "CN_TZ",
    "Store",
    "ST_SEEN",
    "ST_PARSED",
    "ST_SUBMITTED",
    "ST_SETTLED",
    "ST_FAILED",
    "STATE_VERSION",
    "default_state",
    "today_str",
]

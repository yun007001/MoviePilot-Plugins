"""逮顺捉豹插件的纯离线测试。

不依赖 MoviePilot 宿主、不访问网络、不读写用户目录。
运行方式：

    python -m unittest discover -s tests/v3/sbzbjz -p 'test_*.py' -v
"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# 宿主打桩：必须在导入插件之前完成
# ---------------------------------------------------------------------------

_ROOT = Path(__file__).resolve().parents[3]
_PLUGINS_DIR = _ROOT / "plugins.v3"
if str(_PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGINS_DIR))

_app = types.ModuleType("app")
_app.__path__ = []
_app_plugins = types.ModuleType("app.plugins")


class _PluginBase:  # noqa: D101 - 只模拟宿主基类所需的最小行为
    def __init__(self) -> None:
        self.logger = None
        self.config = {}


_app_plugins._PluginBase = _PluginBase
sys.modules["app"] = _app
sys.modules["app.plugins"] = _app_plugins

import sbzbjz  # noqa: E402
from sbzbjz import client as sb_client  # noqa: E402
from sbzbjz import dice, parsers, strategy, store  # noqa: E402


# ---------------------------------------------------------------------------
# 数学
# ---------------------------------------------------------------------------


class TestDice(unittest.TestCase):
    def test_classify_rules(self) -> None:
        self.assertEqual(dice.classify((1, 2, 3)), dice.SHUNZI)
        self.assertEqual(dice.classify((4, 5, 6)), dice.SHUNZI)
        self.assertEqual(dice.classify((6, 5, 4)), dice.SHUNZI)
        self.assertEqual(dice.classify((6, 6, 6)), dice.BAOZI)
        # 重复点数不是顺子
        self.assertEqual(dice.classify((1, 1, 2)), dice.OTHER)
        self.assertEqual(dice.classify((6, 6, 1)), dice.OTHER)
        self.assertEqual(dice.classify((1, 3, 5)), dice.OTHER)

    def test_exhaustive_math(self) -> None:
        counts = dice.verify_math()
        self.assertEqual(counts[dice.SHUNZI], 24)
        self.assertEqual(counts[dice.BAOZI], 6)
        self.assertEqual(counts[dice.OTHER], 186)
        self.assertAlmostEqual(dice.RETURN_RATE[dice.SHUNZI], 7.8 * 24 / 216)
        self.assertAlmostEqual(dice.RETURN_RATE[dice.BAOZI], 33.0 * 6 / 216)
        self.assertLess(dice.RETURN_RATE[dice.BAOZI], 1.0)
        self.assertLess(dice.expected_value(1000, dice.BAOZI), 0)


# ---------------------------------------------------------------------------
# 解析：匹配失败必须报错，不能猜
# ---------------------------------------------------------------------------


class TestParsers(unittest.TestCase):
    def test_extract_tids(self) -> None:
        raw = (
            '<a href="forums.php?action=viewtopic&forumid=71&topicid=101">A</a>'
            '<a href="forums.php?action=viewtopic&forumid=71&topicid=101">B</a>'
            '<a href="forums.php?action=viewtopic&forumid=71&topicid=202">C</a>'
        )
        self.assertEqual(parsers.extract_tids(raw), [101, 202])

    def test_extract_tids_fails_loudly(self) -> None:
        with self.assertRaises(parsers.ParseError) as caught:
            parsers.extract_tids("<div>页面结构变了</div>")
        self.assertEqual(caught.exception.field, "tid")

    def test_dice_chars_and_roll(self) -> None:
        self.assertEqual(parsers.normalize_dice_chars("⚀⚁⚂"), "123")
        title = "本轮开奖时间: 2026-12-05 06:41:15 【 大 2,3,4 】"
        self.assertEqual(parsers.extract_roll(title), (2, 3, 4))
        self.assertEqual(parsers.extract_roll("【 小 6,5,4 】"), (6, 5, 4))
        # 实站顺子/豹子标题（【 顺子 ... 】/【 豹子 ... 】）必须能解析，不能再漏
        self.assertEqual(parsers.extract_roll("本轮开奖时间: 2026-12-05 07:36:39 【 顺子 2,3,4 】"), (2, 3, 4))
        self.assertEqual(parsers.extract_roll("本轮开奖时间: 2026-12-05 08:00:00 【 豹子 6,6,6 】"), (6, 6, 6))
        # 正文格式（已取样，1 楼播报「本轮开奖: 4,3,4 大」）作为可靠兜底
        self.assertEqual(parsers.extract_roll("本轮开奖: 2,3,4 大"), (2, 3, 4))
        # 真正没有任何开奖结果（未开奖）才不猜
        with self.assertRaises(parsers.ParseError):
            parsers.extract_roll("本轮开奖时间: 2026-12-05 07:47:40")

    def test_looks_pending_ignores_other_brackets(self) -> None:
        # 站点页面上「【公告】」之类的方括号到处都是；拿它当「已开奖」信号，
        # 未开奖帖会被误标成 ST_FAILED 永久拉黑，下注目标就恒为空。
        self.assertTrue(parsers.looks_pending("本轮开奖时间: 2026-12-05 15:00:00 【公告】请勿灌水"))
        self.assertFalse(parsers.looks_pending("本轮开奖时间: 2026-12-05 06:41:15 【 大 2,3,4 】"))
        self.assertFalse(parsers.looks_pending("这是个与骰子无关的公告"))

    def test_parse_open_target_picks_only_unsettled_row(self) -> None:
        """现抓列表里挑「唯一在收注」的帖：已开奖的行必须跳过。

        站点的规则很简单——开奖即锁帖，并在标题补上 ``【 大 6,4,6 】``。
        所以「有本轮开奖时间、却没有骰子结果」的那一行就是可下注帖；
        多行命中时取 tid 最大的（板块里最新那一帖）。
        """
        html = (
            '<tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=86299">'
            "本轮开奖时间: 2026-12-05 17:53:01 【 大 5,1,6 】</a></td></tr>"
            '<tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=86300">'
            "本轮开奖时间: 2026-12-05 18:04:02</a></td></tr>"
        )
        self.assertEqual(parsers.parse_open_target(html), 86300)

        # 全是已开奖的行 = 此刻没有可下注帖，返回 0，绝不瞎猜一个
        settled = (
            '<tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=86299">'
            "本轮开奖时间: 2026-12-05 17:53:01 【 大 5,1,6 】</a></td></tr>"
        )
        self.assertEqual(parsers.parse_open_target(settled), 0)
        self.assertEqual(parsers.parse_open_target(""), 0)

    def test_settle_optional_and_strict(self) -> None:
        self.assertIsNone(parsers.try_extract_settle("尚未开奖"))
        raw = (
            "[评分]\n2026-12-05 06:30:41 - aoqilajiao -100 评分理由:颁奖\n"
            "评分总和: -100"
        )
        self.assertEqual(parsers.extract_settle(raw), ("lose", 100))
        # 时间戳里的 -05 绝不能被当成亏损
        self.assertEqual(parsers.extract_settle("评分总和: +780"), ("win", 780))
        with self.assertRaises(parsers.ParseError):
            parsers.extract_settle("2026-12-05 06:30:41 - aoqilajiao -100")

    def test_formhash(self) -> None:
        self.assertEqual(sb_client.find_formhash('<input value="formhash=abc123">'), "abc123")
        self.assertEqual(
            sb_client.find_formhash('<input name="formhash" value="abc123" />'), "abc123"
        )
        self.assertIsNone(sb_client.find_formhash("<html></html>"))

    def test_formhash_tolerates_template_variants(self) -> None:
        """站点换主题就可能换写法，认不出来就等于「永远不下注」。"""
        cases = {
            # 属性顺序反过来
            '<input value="a1b2c3d4" type="hidden" name="formhash" />': "a1b2c3d4",
            # 属性不加引号
            "<input type=hidden name=formhash value=e5f6a7b8>": "e5f6a7b8",
            # 内联 JS
            '<script>var formhash = "0a1b2c3d";</script>': "0a1b2c3d",
            # JSON
            '{"formhash": "9f8e7d6c"}': "9f8e7d6c",
            # 自定义面板的 data 属性
            '<div class="dice" data-formhash="1122334455"></div>': "1122334455",
            # name 与 value 之间夹了别的属性
            '<input type="hidden" name="formhash" id="fh" class="x" value="abcdef12" />': "abcdef12",
        }
        for html, expected in cases.items():
            self.assertEqual(sb_client.find_formhash(html), expected, html)

    def test_formhash_hint_distinguishes_causes(self) -> None:
        """诊断信息要能区分「页面没这个词」和「有但没认出来」。"""
        absent = sb_client.formhash_hint("<html><body>hello</body></html>")
        self.assertIn("一次都没出现", absent)
        present = sb_client.formhash_hint('<form data-token="1"><b>formhash</b></form>')
        self.assertIn("出现", present)
        self.assertIn("formhash", present)

    def test_reply_result_distinguishes_reject_from_success(self) -> None:
        """回帖响应必须判成「成功/被拒」——200 不代表下注成功。"""
        # 成功的返回页：新回复正文会原样出现在页面里
        ok, detail = sb_client.reply_result("...<div>豹子 500</div>...", "豹子 500")
        self.assertTrue(ok, detail)
        self.assertIn("正文", detail)
        # 令牌/权限类错误页：必须判成失败，并把站点原话带进日志
        for page in (
            '<td class="text">您的操作来路不明或 formhash 不正确。</td>',
            '<td class="text">对不起，您两次发表间隔少于 15 秒。</td>',
            '<td class="text">帖子已被锁定，无法回复。</td>',
        ):
            ok, detail = sb_client.reply_result(page, "豹子 500")
            self.assertFalse(ok, page)
            self.assertIn("站点拒绝", detail)
        # 空响应同样不能当成成功
        ok, _detail = sb_client.reply_result("", "豹子 500")
        self.assertFalse(ok)

    def test_page_probe_reports_forms_and_keywords(self) -> None:
        """探针一行说清页面结构，供排查「站点把下注做成了按钮面板」。"""
        html = (
            '<script src="js/dice-panel.js"></script>'
            '<form action="forums.php?action=reply" method="post">'
            '<input type="hidden" name="formhash" value="a1b2c3d4" /></form>'
            '<button title="下注豹子">豹</button>'
        )
        hint = sb_client.page_probe_hint(html)
        self.assertIn("长度", hint)
        self.assertIn("表单", hint)
        self.assertIn("dice-panel.js", hint)
        self.assertIn("下注", hint)

    def test_reply_posts_to_action_post_with_id_and_type(self) -> None:
        """提交目标必须是 ``?action=post``（含 id / type=reply / body / submit）。

        2026-12-05 的真实故障：往 ``?action=reply`` POST，站点只把表单页再吐
        回来，200 且没有报错，于是「看起来下注成功、帖子里根本没有回复」。
        """
        calls: list[dict] = []

        def fake_request(method: str, path: str, **kwargs: object) -> object:
            calls.append({"method": method, "path": path, **kwargs})
            return sb_client.Response(
                url="https://hdsky.me/forums.php?action=viewtopic&topicid=86296",
                status=200,
                text="<div>豹子 958</div>",
                elapsed=0.1,
            )

        sky = sb_client.SkyClient(
            base_url="https://hdsky.me",
            cookie_provider=lambda: "cdb_sid=x",
            min_interval=0,
            max_interval=0,
            sleeper=lambda _s: None,
        )
        sky.request = fake_request  # type: ignore[method-assign]
        resp = sky.reply_bet(86296, "豹子 958", "")

        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "forums.php")
        self.assertEqual(call["params"], {"action": "post"})
        self.assertEqual(
            call["data"],
            {"id": 86296, "type": "reply", "body": "豹子 958", "submit": "提交"},
            "字段名照站点表单来：id / type=reply / body / submit，且不带空 formhash",
        )
        # 必须把完整 Response 交给上层：失败时要靠 status / 落点 URL 定位病因
        self.assertEqual(getattr(resp, "status", 0), 200)

    def test_reply_result_requires_echo(self) -> None:
        """没回显回复正文 = 未确认，不能记成已下注。"""
        ok, detail = sb_client.reply_result(
            '<form id="compose" action="?action=post"></form>', "豹子 958"
        )
        self.assertFalse(ok)
        self.assertIn("未确认", detail)

    def test_echo_only_inside_textarea_is_not_success(self) -> None:
        """正文只出现在编辑框里 = 校验没过、表单被回填，不是新楼层。"""
        page = (
            '<form id="compose" action="?action=post" method="post">'
            '<input type="hidden" name="id" value="86298" />'
            '<textarea name="body">豹子 805</textarea></form>'
        )
        ok, detail = sb_client.reply_result(page, "豹子 805")
        self.assertFalse(ok)
        self.assertIn("编辑框", detail)

    def test_echo_in_post_body_is_success(self) -> None:
        page = (
            '<form id="compose" action="?action=post"><textarea name="body"></textarea></form>'
            '<table class="post"><td class="text">豹子 805</td></table>'
        )
        ok, detail = sb_client.reply_result(page, "豹子 805")
        self.assertTrue(ok, detail)

    def test_reply_digest_flags_the_important_things(self) -> None:
        """失败的证据要一眼看懂：长度 / 是否表单页 / 正文有没有回显。"""
        page = (
            '<form id="compose" action="?action=post">'
            '<input type="hidden" name="id" value="1" /></form>'
            '<div>本站要求先登录</div>'
        )
        digest = sb_client.reply_digest(page, message="豹子 805")
        self.assertIn("长度", digest)
        self.assertIn("仍是回复表单页", digest)
        self.assertIn("正文未回显", digest)
        self.assertIn("本站要求先登录", digest)

    def test_compose_form_hint_lists_hidden_fields(self) -> None:
        """必须能把站点原生 compose 表单整段抠出来（含所有 hidden 字段）。"""
        page = (
            '<form id="search"><input name="q" /></form>'
            '<form id="compose" name="compose" method="post" action="?action=post">'
            '<input type="hidden" name="id" value="86298" />'
            '<input type="hidden" name="type" value="reply" />'
            '<textarea name="body"></textarea>'
            '<input type="submit" name="submit" value="提交" /></form>'
        )
        hint = sb_client.compose_form_hint(page)
        self.assertIn("compose", hint)
        self.assertIn('name="id"', hint)
        self.assertIn('name="type"', hint)
        self.assertIn('name="submit"', hint)

    def test_response_text_accepts_both_shapes(self) -> None:
        """兼容老代码传纯字符串、新代码传 Response。"""
        self.assertEqual(sb_client.response_text("<b>x</b>"), "<b>x</b>")
        resp = sb_client.Response(url="u", status=200, text="abc", elapsed=0.0)
        self.assertEqual(sb_client.response_text(resp), "abc")
        self.assertEqual(sb_client.response_text(None), "")

    def test_mask_never_leaks(self) -> None:
        secret = "abcdefghijklmnopqrstuvwxyz"
        masked = sb_client.mask(f"Cookie: {secret}; formhash=12345678")
        self.assertNotIn(secret, masked)
        self.assertNotIn("12345678", masked)
        self.assertEqual(sb_client.mask_mapping({"cookie": secret})["cookie"], "***")

    def test_extract_userbar(self) -> None:
        # 实站用户条（2026-12-05 取样）：「欢迎回来，sbz ... 魔力值 [使用]: 3,877,828.4」
        raw = (
            '<td id="info_block">欢迎回来，'
            '<a href="userdetails.php?id=109903" class="PowerUser"><b>sbz</b></a> '
            '[<a href="logout.php">退出</a>] [<a href="torrents.php">收藏</a>] '
            '<a href="mybonus.php">魔力值</a> [<a href="mybonus.php">使用</a>]: 3,877,828.4 '
            '邀请 [<a href="invite.php?id=109903">发送</a>]: 0</td>'
        )
        info = parsers.extract_userbar(raw)
        self.assertEqual(info["username"], "sbz")
        self.assertAlmostEqual(info["magic"], 3877828.4)
        self.assertEqual(info["magic_text"], "3,877,828.4")
        # 空页面 / 结构不符：不猜，返回空值
        empty = parsers.extract_userbar("")
        self.assertEqual(empty["username"], "")
        self.assertIsNone(empty["magic"])

    def test_real_site_settle_wording(self) -> None:
        """回归：实站结算原文没有「评分总和」，是「-5000 评分理由:兑奖」。

        2026-12-05 的面板就是这个病：12 笔下注、盈亏恒 +0、赢 0 输 0。
        原因是正则只认「评分总和」，而本站「兑奖」这一路根本不输出这四个字，
        于是每一笔都卡在待结算，永远结算不了。
        """
        lose = (
            '<div><a href="x#pid1081842">#pid1081842</a>'
            '<a href="userdetails.php?id=105499">merry59814</a>'
            '<div class="postcontent">大 5000</div>'
            "<div>【评分】<br />2026-12-05 18:26:45 - aoqilajiao -5000 评分理由:兑奖</div></div>"
        )
        self.assertEqual(parsers.extract_settle(lose), ("lose", 5000))
        # 颁奖那一版仍带「评分总和」，也要继续认
        win = "<div>【评分】 2026-12-05 06:30:41 - aoqilajiao +780 评分理由:颁奖 评分总和: +780</div>"
        self.assertEqual(parsers.extract_settle(win), ("win", 780))
        # 时间戳里的 -05 绝不能被当成金额
        self.assertEqual(parsers.extract_settle(lose)[1], 5000)

    def test_settle_only_counts_my_own_floor(self) -> None:
        """同帖别人的评分绝不能算到我们账上。

        86303 里 merry59814 押「大 5000」被扣 5000；如果全页抓第一个评分，
        我们那笔还没结算的下注会被误判成「输了 5000」。
        """
        other_scored = (
            '<div><a href="x#pid1081000">#pid1081000</a>'
            '<a href="userdetails.php?id=111">someoneelse</a>'
            '<div class="postcontent">大 900</div>'
            "<div>【评分】 2026-12-05 18:20:00 - aoqilajiao -900 评分理由:兑奖</div></div>"
            '<div><a href="x#pid1082000">#pid1082000</a>'
            '<a href="userdetails.php?id=999">sbz</a>'
            '<div class="postcontent">豹子 602</div></div>'
        )
        self.assertIsNone(
            parsers.extract_settle_for_bet(other_scored, "豹子 602", username="sbz"),
            "我们那一楼还没有评分 → 必须返回 None，不能拿别人的 -900 顶替",
        )
        # 我们自己那楼真出评分了才算
        mine_scored = other_scored.replace(
            '<div class="postcontent">豹子 602</div>',
            '<div class="postcontent">豹子 602</div>'
            "<div>【评分】 2026-12-05 18:32:00 - aoqilajiao -602 评分理由:兑奖</div>",
        )
        self.assertEqual(
            parsers.extract_settle_for_bet(mine_scored, "豹子 602", username="sbz"),
            ("lose", 602),
        )
        # 正文为空时宁可不算，也不猜
        self.assertIsNone(parsers.extract_settle_for_bet(mine_scored, "", username="sbz"))

    def test_settle_matches_pinyin_and_chinese(self) -> None:
        """历史记录里正文有拼音（baozi 958）也有中文（豹子 813），两种都要认。

        2026-12-05 的探针显示待结算帖的正文是 ``baozi 958``，而当天新下的注
        是「豹子 813」。只用一种写法去楼层里找，另一批永远结算不了。
        """
        page_cn = (
            '<div><a href="x#pid1081842">#pid1081842</a>'
            '<a href="userdetails.php?id=109903">sbz</a>'
            '<div class="postcontent">豹子 813</div>'
            "<div>【评分】 2026-12-05 18:59:49 - aoqilajiao -813 评分理由:兑奖</div></div>"
        )
        self.assertEqual(
            parsers.extract_settle_for_bet(page_cn, "baozi 813", username="sbz"),
            ("lose", 813),
            "记账存的是拼音，页面是中文，也要匹配上",
        )
        self.assertEqual(
            parsers.extract_settle_for_bet(page_cn, "豹子 813", username="sbz"),
            ("lose", 813),
        )
        variants = parsers.bet_text_variants("豹子 958")
        self.assertIn("baozi 958", variants)
        self.assertIn("baozi958", variants)
        # 只替换开头的玩法词，别把「大概」这种词也改了
        self.assertNotIn("dagai", parsers.bet_text_variants("大概 5"))


# ---------------------------------------------------------------------------
# 存储：状态机、幂等、风控
# ---------------------------------------------------------------------------


class TestStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_history_newest_first_and_dedup(self) -> None:
        self.assertTrue(self.store.add_history(1, (1, 2, 3), dice.SHUNZI))
        self.assertFalse(self.store.add_history(1, (1, 2, 3), dice.SHUNZI))
        self.assertTrue(self.store.add_history(2, (6, 6, 6), dice.BAOZI))
        history = self.store.history()
        self.assertEqual([h["tid"] for h in history], [2, 1])

    def test_history_sorted_by_draw_time_desc(self) -> None:
        # 真机现象：历史按「扫描到该帖的先后」插入，而扫描是随机打乱的，导致
        # 「13:01 排在 13:12 前面」。history() 必须按开奖时间倒序返回，否则页面
        # 「逐把开奖结果」顺序错乱，且依赖顺序的遗漏(current_miss)也会算错。
        self.store.add_history(86610, (2, 2, 4), dice.OTHER, at="2026-12-07 13:01:31")
        self.store.add_history(86608, (1, 2, 4), dice.OTHER, at="2026-12-07 12:39:28")
        self.store.add_history(86607, (1, 1, 5), dice.OTHER, at="2026-12-07 12:28:37")
        self.store.add_history(86611, (1, 2, 6), dice.SHUNZI, at="2026-12-07 13:12:43")
        order = [h["tid"] for h in self.store.history()]
        self.assertEqual(order, [86611, 86610, 86608, 86607])

    def test_status_transitions(self) -> None:
        ok, reason = self.store.check_risk(max_bets_per_day=1)
        self.assertTrue(ok, reason)
        self.store.record_bet(11, dice.SHUNZI, 500)
        self.assertEqual(self.store.thread_status(11), store.ST_SUBMITTED)
        # submitted 之后不能被回退
        self.store.upsert_thread(11, status=store.ST_SEEN)
        self.assertEqual(self.store.thread_status(11), store.ST_SUBMITTED)
        # 只有结算能推进
        self.store.record_settle(11, "win", 780)
        self.assertEqual(self.store.thread_status(11), store.ST_SETTLED)
        self.assertEqual(self.store.day_snapshot()["profit"], 780)
        self.assertEqual(self.store.pending_settle(), [])

    def test_risk_gates(self) -> None:
        self.store.record_bet(1, dice.SHUNZI, 600)
        ok, reason = self.store.check_risk(max_bets_per_day=1)
        self.assertFalse(ok)
        self.assertIn("下注次数", reason)
        ok, reason = self.store.check_risk(max_stake_per_day=500)
        self.assertFalse(ok)
        self.assertIn("投入", reason)
        self.store.halt_day("测试停牌")
        ok, reason = self.store.check_risk()
        self.assertFalse(ok)
        self.assertIn("测试停牌", reason)

    def test_stop_loss_ignores_backfilled_old_settlement(self) -> None:
        # 止损必须看「今日真实盈亏」。往日积压注补结算时，若把旧账也算进今天，
        # 就会「今日只下几笔却巨亏几万」，把当日止损顶爆、当天再也下不了注。
        self.store.roll_day()
        self.store.record_bet(1, dice.SHUNZI, 600)
        self.store.record_settle(1, "lose", -9000, when="2026-12-05T10:00:00+08:00")
        self.assertEqual(self.store.day_snapshot()["profit"], 0)
        ok, reason = self.store.check_risk(stop_loss=20000)
        self.assertTrue(ok, reason)
        # 今日真亏越过止损线才拦
        self.store.record_bet(2, dice.SHUNZI, 600)
        self.store.record_settle(2, "lose", -25000)
        ok2, reason2 = self.store.check_risk(stop_loss=20000)
        self.assertFalse(ok2)
        self.assertIn("止损", reason2)

    def test_sync_day_from_ledger_repairs_legacy_pollution(self) -> None:
        # 0.2.38 之前补结算把旧账写进 day，遗留成「今日亏几万」；重算后应回到真值。
        self.store.roll_day()
        self.store.record_bet(1, dice.SHUNZI, 600)
        self.store.record_settle(1, "lose", -600)
        self.store._state["day"]["profit"] = -99999  # 模拟历史污染
        self.store.sync_day_from_ledger()
        day = self.store.day_snapshot()
        self.assertEqual(day["profit"], -600)
        self.assertEqual(day["bets"], 1)
        self.assertEqual(day["staked"], 600)
        self.assertEqual(day["losses"], 1)

    def test_clear_halt_resumes_and_resets_failures(self) -> None:
        # 停盘是持久化的，且只在次日 roll_day 自动恢复；clear_halt 提供当天恢复入口
        self.store.record_error("旧结算 bug 反复触发失败")
        self.store.record_error("又失败")
        self.store.halt_day("连续失败 2 次，已停止当日任务")
        ok, _reason = self.store.check_risk()
        self.assertFalse(ok)

        self.store.clear_halt()
        ok, reason = self.store.check_risk()
        self.assertTrue(ok, reason)
        self.assertEqual(self.store.summary()["consecutive_failures"], 0)
        self.assertFalse(self.store.day_snapshot()["halted"])
        self.assertEqual(self.store.day_snapshot()["halt_reason"], "")

    def test_auto_recover_halt_only_for_soft_stop(self) -> None:
        # 软停盘（连续失败）即使失败计数仍是触发上限的残留值，也必须自动解除并清零。
        # 停盘后每轮被 check_risk 拦住、走不到清零，计数永远不会自己归零（旧写法
        # 正因为要求"已归零才解除"而永远解不了）。
        self.store.record_error("结算 bug 触发失败")
        self.store.record_error("再失败")
        self.store.halt_day("连续失败 5 次，已停止当日任务")
        self.assertEqual(self.store.summary()["consecutive_failures"], 2)
        self.assertTrue(self.store.auto_recover_halt())
        self.assertEqual(self.store.summary()["consecutive_failures"], 0)
        ok, _reason = self.store.check_risk()
        self.assertTrue(ok)
        self.assertFalse(self.store.day_snapshot()["halted"])
        self.assertEqual(self.store.day_snapshot()["halt_reason"], "")

        # 硬故障（Cookie 失效）不能被 auto_recover 误解除
        self.store.halt_day("站点 Cookie 失效，需重新登录")
        self.assertFalse(self.store.auto_recover_halt())
        ok, _reason = self.store.check_risk()
        self.assertFalse(ok)

    def test_pending_settle_newest_first_and_skips_giveup(self) -> None:
        # 新注优先：按 bet_at 倒序，避免老帖永久霸占有限的结算批次
        self.store.record_bet(1, dice.SHUNZI, 500)
        self.store.record_bet(2, dice.SHUNZI, 500)
        self.store.record_bet(3, dice.SHUNZI, 500)
        self.store.upsert_thread(1, bet_at="2026-12-06T10:00:00+08:00")
        self.store.upsert_thread(2, bet_at="2026-12-06T11:00:00+08:00")
        self.store.upsert_thread(3, bet_at="2026-12-06T12:00:00+08:00")
        self.assertEqual([x["tid"] for x in self.store.pending_settle()], [3, 2, 1])
        # 标记放弃后不再出现在待结算队列
        self.assertTrue(self.store.record_settle_attempt(3, limit=1))
        self.assertEqual([x["tid"] for x in self.store.pending_settle()], [2, 1])

    def test_record_settle_attempt_gives_up_on_limit_or_age(self) -> None:
        self.store.record_bet(50, dice.BAOZI, 500)
        self.store.upsert_thread(50, bet_at=datetime.now(store.CN_TZ).isoformat())
        # 次数未到、账龄很短 -> 不放弃
        self.assertFalse(self.store.record_settle_attempt(50, limit=3, max_age_hours=12))
        self.assertFalse(self.store.record_settle_attempt(50, limit=3, max_age_hours=12))
        # 第三次达到上限 -> 放弃
        self.assertTrue(self.store.record_settle_attempt(50, limit=3, max_age_hours=12))
        # 账龄超过 12 小时的老注 -> 一次就放弃
        self.store.record_bet(51, dice.BAOZI, 500)
        self.store.upsert_thread(51, bet_at="2026-01-01T00:00:00+08:00")
        self.assertTrue(self.store.record_settle_attempt(51, limit=99, max_age_hours=12))

    def test_failures_and_roll_day(self) -> None:
        self.store.record_error("失败一次")
        self.assertEqual(self.store.summary()["consecutive_failures"], 1)
        self.store.reset_failures()
        self.assertEqual(self.store.summary()["consecutive_failures"], 0)
        old = datetime(2000, 1, 1, tzinfo=store.CN_TZ)
        self.assertTrue(self.store.roll_day(old))
        self.assertEqual(self.store.day_snapshot()["bets"], 0)

    def test_period_stats_and_profile(self) -> None:
        # 下注 + 结算都进 append-only 流水；周期统计以流水为准
        self.store.record_bet(7, dice.SHUNZI, 500)
        self.store.record_settle(7, "win", 3900)
        stats = self.store.period_stats()
        # ledger 时间戳是"现在"，所以今日/年度都应包含这一笔
        self.assertEqual(stats["today"]["bets"], 1)
        self.assertEqual(stats["today"]["profit"], 3900)
        self.assertEqual(stats["today"]["wins"], 1)
        self.assertEqual(stats["year"]["bets"], 1)
        # 账户资料缓存
        self.store.set_profile("sbz", 3877828.4, "3,877,828.4")
        prof = self.store.profile()
        self.assertEqual(prof["username"], "sbz")
        self.assertAlmostEqual(prof["magic"], 3877828.4)

    def test_period_stats_counts_pending(self) -> None:
        """未结算的下注必须单独计入 pending。

        面板曾出现「12 笔 / 盈亏 +0 / 赢 0 输 0」，看着像随便糊了个 0；
        真相是 12 笔全卡在待结算（结算正则没匹配上）。pending 暴露出来，
        用户才能一眼看出「不是没算，是还没开奖」。
        """
        self.store.record_bet(1001, "豹子", 500, bet_text="豹子 500")
        self.store.record_bet(1002, "顺子", 500, bet_text="顺子 500")
        self.store.record_settle(1001, "win", 780)
        stats = self.store.period_stats()
        self.assertEqual(stats["today"]["bets"], 2)
        self.assertEqual(stats["today"]["wins"], 1)
        self.assertEqual(stats["today"]["pending"], 1, "1002 还没结算")
        self.store.record_settle(1002, "lose", 500)
        self.assertEqual(self.store.period_stats()["today"]["pending"], 0)


# ---------------------------------------------------------------------------
# 策略：负期望声明跟着建议走（页面/接口侧），通知正文不再重复整段
# ---------------------------------------------------------------------------


class TestStrategy(unittest.TestCase):
    def test_summarize_keys(self) -> None:
        summary = strategy.summarize([], 300)
        for key in (
            "sample_size",
            "window",
            "stats",
            "table",
            "disclaimer",
            "ban_note",
            "sample_hint",
        ):
            self.assertIn(key, summary)
        self.assertEqual(summary["sample_size"], 0)

    def test_suggest_skip_and_bet(self) -> None:
        # 36 期：顺子 8 期未出（比值 1.0），豹子 35 期未出（比值 1.0）→ 平局
        history = [
            {"tid": i, "roll": [1, 2, 3] if i == 8 else ([2, 2, 2] if i == 35 else [1, 3, 5]),
             "play": dice.SHUNZI if i == 8 else (dice.BAOZI if i == 35 else dice.OTHER)}
            for i in range(36)
        ]
        skipped = strategy.suggest(
            history,
            miss_threshold={dice.SHUNZI: 99, dice.BAOZI: 99},
            min_sample=1,
        )
        self.assertEqual(skipped["action"], strategy.ACTION_SKIP)
        skip_notice = strategy.format_notice(skipped)
        self.assertIn("不出手", skip_notice)
        # 需求变更：整段声明不进通知，但建议本身仍原样携带
        self.assertNotIn("赌徒谬误", skip_notice)
        self.assertIn("负期望", skipped["disclaimer"])

        bet = strategy.suggest(
            history,
            miss_threshold={dice.SHUNZI: 0, dice.BAOZI: 0},
            min_bet=500,
            max_bet=500,
            min_sample=1,
            rand_int=lambda _a, _b: 500,
        )
        self.assertEqual(bet["action"], strategy.ACTION_BET)
        self.assertEqual(bet["play"], dice.BAOZI)  # 比值相同才看返还率
        self.assertEqual(bet["amount"], 500)
        self.assertLess(bet["expected_net"], 0)
        notice = strategy.format_notice(bet)
        self.assertIn("返还率", notice)
        self.assertIn("期望净收益", notice)
        # 通知末尾不再追加免责声明整段，避免被当噪音略过
        self.assertNotIn("赌徒谬误", notice)
        self.assertNotIn("负期望提示", notice)
        self.assertTrue(notice.endswith("理由：" + bet["reason"]))
        # 页面与 /stats 仍拿得到声明原文
        self.assertIn("赌徒谬误", bet["disclaimer"])

    def test_thresholds_derived_from_geometry(self) -> None:
        self.assertEqual(strategy.expected_miss(dice.SHUNZI), 8)
        self.assertEqual(strategy.expected_miss(dice.BAOZI), 35)
        self.assertEqual(
            strategy.DEFAULT_MISS_THRESHOLD,
            {dice.SHUNZI: 8, dice.BAOZI: 35},
        )

    def test_sample_gate_blocks_thin_history(self) -> None:
        history = [{"roll": [1, 3, 5], "play": dice.OTHER} for _ in range(30)]
        result = strategy.suggest(
            history,
            miss_threshold={dice.SHUNZI: 0, dice.BAOZI: 0},
            min_sample=120,
        )
        self.assertEqual(result["action"], strategy.ACTION_SKIP)
        self.assertIn("样本不足", result["reason"])

    def test_tie_break_prefers_larger_normalized_miss(self) -> None:
        # 30 期都没出：顺子比值 30/8=3.75，豹子比值 30/35=0.86 → 应出顺子
        history = [{"roll": [1, 3, 5], "play": dice.OTHER} for _ in range(30)]
        result = strategy.suggest(
            history,
            miss_threshold={dice.SHUNZI: 0, dice.BAOZI: 0},
            min_sample=1,
        )
        self.assertEqual(result["action"], strategy.ACTION_BET)
        self.assertEqual(result["play"], dice.SHUNZI)
        self.assertIn("平均等待期", result["reason"])


# ---------------------------------------------------------------------------
# 插件：宿主契约与一轮闭环（假客户端）
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self) -> None:
        self.daily_count = 0
        self.replies: list[tuple[int, str, str]] = []
        self.html = (
            "<tr><td>"
            '<a href="forums.php?action=viewtopic&forumid=71&topicid=777">'
            "本轮开奖时间: 2026-12-05 06:41:15 【 大 2,3,4 】</a>"
            "</td></tr>"
        )
        # 可选：列表页里追加一个「尚未开奖」的帖子，作为下注目标。
        self.pending_tid: int | None = None
        self.pending_draw: str = "2026-12-05 15:00:00"
        # 站点把回复区做成 AJAX 面板时，帖子页 HTML 里根本不含 formhash。
        # 置 False 模拟这种站点，用来验证「换页面兜底」这条路径。
        self.thread_has_formhash = True
        # 首页/控制面板上的 formhash（NexusPHP 同一会话下与帖子页同值）。
        self.home_formhash = "cafe1234beef"
        self.home_calls: list[str] = []
        # 回复表单页（?action=reply）上的 formhash。默认留空＝模拟「这一页也
        # 不带令牌」的最坏情况，需要时由用例显式赋值。
        self.reply_formhash = ""
        self.reply_page_calls: list[int] = []
        # 回帖响应正文。None＝正常成功（返回页里带本次回复正文）；
        # 赋成错误页 / 表单页就能验证「被拒或没回显一律不记账」。
        self.reply_response: str | None = None
        # 按 tid 指定的回帖响应（用来模拟「这一帖已锁定、下一帖能发」）
        self.reply_response_by_tid: dict[int, str] = {}
        # 分类计数：daily_count 里还混着账户刷新等请求，断言时不好用。
        self.list_pages: list[int] = []
        self.thread_tids: list[int] = []

    def fetch_list(self, forumid: int, page: int = 1, **_kwargs: object) -> str:
        self.daily_count += 1
        self.list_pages.append(page)
        html = self.html
        if self.pending_tid:
            html += (
                "<tr><td>"
                f'<a href="forums.php?action=viewtopic&forumid=71&topicid={self.pending_tid}">'
                f"本轮开奖时间: {self.pending_draw}</a>"
                "</td></tr>"
            )
        return html

    def fetch_thread(self, tid: int, page: int = 1, **_kwargs: object) -> str:
        self.daily_count += 1
        self.thread_tids.append(tid)
        formhash = (
            '<input type="hidden" name="formhash" value="deadbeef1234" />'
            if self.thread_has_formhash
            else ""
        )
        if self.pending_tid and tid == self.pending_tid:
            # 尚未开奖：标题只有时间、没有【】结果。
            return f"本轮开奖时间: {self.pending_draw}{formhash}"
        return f"本轮开奖时间: 2026-12-05 06:41:15 【 大 2,3,4 】{formhash}"

    def fetch_reply_page(self, tid: int, **_kwargs: object) -> str:
        """回复表单页：NexusPHP 只有这一页真正渲染 formhash。"""
        self.daily_count += 1
        self.reply_page_calls.append(tid)
        token = (
            f'<input type="hidden" name="formhash" value="{self.reply_formhash}" />'
            if self.reply_formhash
            else ""
        )
        return f'<form action="forums.php?action=reply" method="post">{token}<textarea name="body"></textarea></form>'

    def fetch_home(self, path: str = "index.php", **_kwargs: object) -> str:
        self.daily_count += 1
        self.home_calls.append(path)
        return (
            f"欢迎回来"
            f'<input type="hidden" name="formhash" value="{self.home_formhash}" />'
        )

    def reply_bet(self, tid: int, message: str, formhash: str, **_kwargs: object) -> str:
        self.daily_count += 1
        self.replies.append((tid, message, formhash))
        if tid in self.reply_response_by_tid:
            return self.reply_response_by_tid[tid]
        if self.reply_response is not None:
            return self.reply_response
        # 成功的正常样子：提交后跳到帖子页，新楼层就在返回页里
        return f'<div class="postcontent">{message}</div>'

    def mark_notice_read(self, **_kwargs: object) -> str:
        self.daily_count += 1
        return ""

    def reset_daily(self) -> None:
        self.daily_count = 0


class TestPlugin(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.client = _FakeClient()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = self.client
        self.plugin._notify = False

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def test_contract_surface(self) -> None:
        self.assertEqual(self.plugin.plugin_name, "逮顺捉豹")
        for method in (
            "init_plugin",
            "get_state",
            "get_form",
            "get_page",
            "get_api",
            "get_service",
            "get_command",
            "stop_service",
        ):
            self.assertTrue(callable(getattr(self.plugin, method)), method)

    def test_form_ids_match_defaults(self) -> None:
        form, default = self.plugin.get_form()
        # V3 结构：VForm > VRow > VCol > 控件 props.model
        self.assertEqual(len(form), 1)
        self.assertEqual(form[0]["component"], "VForm")
        ids: list[str] = []
        components: set[str] = set()
        for row in form[0]["content"]:
            self.assertEqual(row["component"], "VRow")
            for col in row["content"]:
                self.assertEqual(col["component"], "VCol")
                for widget in col["content"]:
                    components.add(widget["component"])
                    ids.append(widget["props"]["model"])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(default))
        self.assertIn("only_notify", ids)
        self.assertIn("cron", ids)
        self.assertTrue(components.issubset({"VSwitch", "VTextField", "VSelect"}))
        select_models = [
            w["props"]["model"]
            for row in form[0]["content"]
            for col in row["content"]
            for w in col["content"]
            if w["component"] == "VSelect"
        ]
        self.assertEqual(select_models, ["notify_scope", "site_name", "plays"])

    def test_page_and_api(self) -> None:
        elements = self.plugin.get_page()
        self.assertIsInstance(elements, list)
        self.assertGreater(len(elements), 3)
        self.assertTrue(all(x["component"] == "VCard" for x in elements))
        paths = [item["path"] for item in self.plugin.get_api()]
        self.assertEqual(
            paths, ["/status", "/history", "/stats", "/run", "/resume", "/settle"]
        )
        for item in self.plugin.get_api():
            self.assertIn(item["auth"], ("bear", "apikey"))
            self.assertNotEqual(item["auth"], "none")

    def test_state_disabled_and_ready(self) -> None:
        # V3 契约：get_state() 必须返回 bool（宿主直接塞进 state: Optional[bool]），
        # 返回 (bool, str) 元组会导致插件列表/配置页序列化失败而整片空白。
        self.plugin._enabled = False
        self.assertIs(self.plugin.get_state(), False)
        self.plugin._enabled = True
        state = self.plugin.get_state()
        self.assertIsInstance(state, bool)
        self.assertIs(state, True)
        # 可读状态说明改用 _state_text()；读不到 Cookie 时如实提示降级
        self.assertEqual(
            self.plugin._state_text(),
            "运行中（自动下注已降级为只提示：读不到站点 Cookie）",
        )

    def test_bad_pattern_falls_back(self) -> None:
        self.plugin._apply_config({"thread_pattern": "([unclosed"})
        self.assertEqual(self.plugin._thread_pattern, parsers.DEFAULT_THREAD_PATTERN)

    def test_run_round_is_idempotent_and_no_bet_without_cookie(self) -> None:
        # 读不到站点 Cookie 时：建议照发、但不回帖（唯一硬闸）。
        first = self.plugin._run_round("test")
        self.assertTrue(first["ok"], first["message"])
        self.assertEqual(first["scanned"], 1)
        self.assertEqual(first["new_records"], 1)
        self.assertEqual(self.client.replies, [])
        self.assertEqual(self.store.history()[0]["roll"], [2, 3, 4])

        second = self.plugin._run_round("test")
        self.assertTrue(second["ok"], second["message"])
        # 同一 tid 不重复入库
        self.assertEqual(len(self.store.history()), 1)
        self.assertEqual(self.client.replies, [])
        self.assertEqual(second["new_records"], 0)

    def test_stop_loss_only_blocks_betting_not_scan(self) -> None:
        # 关键修复：止损触发只停「下注」，绝不能把「采集开奖 + 结算」也整轮 skip。
        # 旧版 check_risk 一失败就 _finish，真机表现为「止损后数据停在 13:12、
        # 两个小时没有新开奖」。本版应：扫描/采集照常，只是本轮不下注。
        self.plugin._stop_loss = 1000
        self.store.roll_day()  # 先把 day.date 落到今天，否则 _run_round 开头的 roll_day 会清零
        self.store.record_bet(1, dice.SHUNZI, 500)
        self.store.record_settle(1, "lose", -5000)  # 今日盈亏 -5000，已破止损线
        out = self.plugin._run_round("test")
        self.assertTrue(out["ok"], out["message"])
        # 扫描与采集照常进行
        self.assertGreaterEqual(out["scanned"], 1)
        self.assertEqual(out["new_records"], 1)
        # 但本轮明确不允许下注
        self.assertFalse(out.get("bet_allowed", True))
        self.assertEqual(self.client.replies, [])

    def test_run_round_bets_when_suggested_and_cookie_present(self) -> None:
        # 建议即下注：只要策略给出建议、读得到 Cookie、且本轮有「尚未开奖」的
        # 帖子可回复，就真正回帖到那个未开奖帖（绝不能回已开奖的历史帖）。
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        # 列表里追加一个「尚未开奖」的帖子，作为本轮唯一合法下注目标。
        self.client.pending_tid = 888
        self.client.pending_draw = "2026-12-05 15:00:00"
        out = self.plugin._run_round("test")
        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(out["action"], strategy.ACTION_BET)
        self.assertEqual(len(self.client.replies), 1)
        tid, message, _formhash = self.client.replies[0]
        # 回帖目标是未开奖帖 888，而不是已开奖的历史帖 777。
        self.assertEqual(tid, 888)
        self.assertIn(out["suggestion"]["play_name"], message)
        self.assertEqual(len(out["bets"]), 1)

    def test_bets_even_when_thread_page_has_no_formhash(self) -> None:
        """回归：帖子页没有 formhash 也必须**立刻**发出回帖，不许先去翻别的页面。

        2026-12-05 实测：为了凑令牌，下注前要多发 3~4 个请求
        （17:53:16 抓回复页 → 17:54:36 才回帖，整整 80 秒），等令牌拿到，
        目标帖早被站点锁定开奖了。本站在整站都不渲染 formhash，正确做法是
        **空令牌直接发**；只有真被令牌类错误拒绝时，才回头去找令牌。
        """
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888
        self.client.thread_has_formhash = False

        out = self.plugin._run_round("test")

        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(len(self.client.replies), 1, "帖子页没有表单也必须能发出去")
        tid, _message, formhash = self.client.replies[0]
        self.assertEqual(tid, 888)
        self.assertEqual(formhash, "", "空令牌直接发，不为凑令牌多跑请求")
        self.assertEqual(len(out["bets"]), 1)
        self.assertEqual(self.client.reply_page_calls, [], "下注前不该抓回复表单页")

    def test_formhash_comes_from_reply_page_first(self) -> None:
        """回归：实站帖子页 / index.php / usercp.php 全都不含 formhash。

        2026-12-05 的日志三页都是「全文一次都没出现 formhash 字样」，
        说明站点只在**回复表单页**（``?action=reply``）渲染令牌。
        这里把三处都置空、只给回复页一个令牌，验证取令牌会先去那一页。
        """
        self.client.thread_has_formhash = False
        self.client.home_formhash = ""
        self.client.reply_formhash = "beef1234cafe"

        token = self.plugin._ensure_formhash(888, self.client)

        self.assertEqual(token, "beef1234cafe", "必须用回复表单页上的令牌")
        self.assertIn(888, self.client.reply_page_calls)
        # 回复页命中就不要再跑后面的兜底链
        self.assertNotIn("usercp.php", self.client.home_calls)

    def test_formhash_absent_stops_further_hunting(self) -> None:
        """一处都找不到时记下「本站没有令牌」，之后不再重复白跑请求。

        2026-12-05 实测：为了找 formhash，每注要多发 3-4 个请求（17:53:16 抓
        回复页 → 17:54:36 才把回帖发出去），80 秒的延迟正好让帖子被自动锁定。
        """
        self.client.thread_has_formhash = False
        self.client.home_formhash = ""
        self.client.reply_formhash = ""

        self.assertEqual(self.plugin._ensure_formhash(888, self.client), "")
        self.assertTrue(self.plugin._formhash_absent, "找不到就要记住，别每注重来")

        before = len(self.client.reply_page_calls) + len(self.client.home_calls)
        self.assertEqual(self.plugin._ensure_formhash(889, self.client), "")
        after = len(self.client.reply_page_calls) + len(self.client.home_calls)
        self.assertEqual(before, after, "记下之后不许再发请求")

    def test_bet_attempted_even_without_any_formhash(self) -> None:
        """没有令牌也要**立刻**发出去，不许为了找令牌先白跑几趟。

        2026-12-05 的教训：为了找 formhash，每注先抓回复页、帖子页、index.php、
        usercp.php（限速 10-30 秒一次），17:53:16 开始、17:54:36 才发出去，
        帖子在这 80 秒里被自动锁定，回帖全被拒。所以「先发、被拒再找令牌」。
        """
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888
        self.client.thread_has_formhash = False
        self.client.home_formhash = ""
        self.client.reply_formhash = ""

        out = self.plugin._run_round("test")

        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(len(self.client.replies), 1, "空令牌也要发一次")
        self.assertEqual(self.client.replies[0][2], "")
        self.assertEqual(len(out["bets"]), 1)
        # 关键：下注前不许为了令牌去抓回复页（那几趟就是 80 秒延迟的来源）
        self.assertEqual(
            self.client.reply_page_calls, [], "下注前不该先去抓回复表单页"
        )

    def test_rejected_reply_is_never_booked_as_bet(self) -> None:
        """站点回一张红字错误页（HTTP 200）时，绝不能记成「已下注」。"""
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888
        self.client.reply_response = (
            '<td class="text"><b>对不起</b><br />您的操作来路不明或 formhash 不正确。</td>'
        )

        out = self.plugin._run_round("test")

        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(len(self.client.replies), 1, "该发的请求还是发出了")
        self.assertEqual(out["bets"], [], "被拒的回帖不能算已下注")
        self.assertEqual(self.store.day_snapshot()["bets"], 0)
        self.assertIn("回帖被拒", self.store.summary()["last_error"])

    def test_same_thread_is_never_bet_twice(self) -> None:
        """同一帖（= 同一期）只下一次：第二次轮次必须跳过，不能重复回复。

        2026-12-05 真实日志：18:10:07 往 86302 回了「豹子 841」，18:14:26
        现抓列表发现 86302 还没开奖（18:15 才开），于是又回了「豹子 939」——
        同一期押了两注，白烧魔力还可能被站点判灌水。
        """
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888

        first = self.plugin._run_round("test")
        self.assertTrue(first["ok"], first["message"])
        self.assertEqual(len(self.client.replies), 1, "第一次该下注")

        second = self.plugin._run_round("test")
        self.assertTrue(second["ok"], second["message"])
        self.assertEqual(
            len(self.client.replies), 1, "同一帖第二轮绝不能再回复一次"
        )
        self.assertEqual(second["bets"], [])
        self.assertEqual(self.store.day_snapshot()["bets"], 1)

    def test_locked_target_rolls_forward_to_next_tid(self) -> None:
        """目标帖已被锁定（= 刚开奖）时，顺延到下一帖再发一次。

        2026-12-05 的真实日志：插件往 86300 回帖，站点答「该主题已被锁定」。
        话题 id 是连号的，开奖即锁帖，下一号正是新一轮——所以被锁不该直接
        放弃这一轮，而应该换下一帖重发。这是「有建议但站点没回复」的最后
        一道保险。
        """
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888
        # 889 是列表里**真实存在的骰子帖**（已开奖），顺延只允许落到它这种帖子上。
        # 2026-12-05 的教训：86303 被锁后盲顺延到 86304，而 86304 是普通主题帖。
        self.client.html += (
            '<a href="forums.php?action=viewtopic&forumid=71&topicid=889">'
            "本轮开奖时间: 2026-12-05 07:00:00 【 大 1,2,3 】</a>"
        )
        self.client.reply_response_by_tid[888] = (
            '<td class="text"><b>对不起</b><br />该主题已被锁定，无法回复。</td>'
        )

        out = self.plugin._run_round("test")

        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(
            [tid for tid, _m, _f in self.client.replies],
            [888, 889],
            "被锁后要顺延到 889 重试",
        )
        self.assertEqual(len(out["bets"]), 1)
        self.assertEqual(out["bets"][0]["tid"], 889, "记账记在真正发出去的那一帖")
        self.assertEqual(self.store.day_snapshot()["bets"], 1)

    def test_bootstrap_then_incremental(self) -> None:
        """首轮补齐中；样本达标后只翻列表页，不再重复抓老帖详情。"""
        first = self.plugin._run_round("test")
        self.assertTrue(first["ok"], first["message"])
        self.assertTrue(first["bootstrapping"])
        self.assertEqual(first["sample_size"], 1)
        self.assertEqual(len(self.store.history()), 1)

        self.plugin._bootstrap_size = 1
        self.client.list_pages.clear()
        self.client.thread_tids.clear()
        second = self.plugin._run_round("test")
        self.assertTrue(second["ok"], second["message"])
        self.assertFalse(second["bootstrapping"])
        self.assertEqual(second["scanned"], 0)
        self.assertEqual(len(self.store.history()), 1)
        # 增量阶段只翻 max_pages 页列表（默认 4），没有再请求详情页（账户刷新那一次不算采集请求）
        self.assertEqual(len(self.client.list_pages), 4)
        self.assertEqual(self.client.thread_tids, [])

    def test_status_api_shape(self) -> None:
        payload = self.plugin.api_status()
        self.assertTrue(payload["success"])
        self.assertIn("day", payload["data"])
        self.assertIn("totals", payload["data"])
        stats = self.plugin.api_stats()
        self.assertIn("disclaimer", stats["data"])


class _FakeSiteRow:
    """模拟 ORM 站点行（属性访问式）。"""

    def __init__(self, name: str, domain: str, cookie: str) -> None:
        self.name = name
        self.domain = domain
        self.cookie = cookie


class _FakeSitesHelper:
    """模拟 v3 的 ``SitesHelper``：**实例方法** + dict 形态站点 + get_indexer。"""

    def __init__(self) -> None:
        self.rows = [{"name": "hdsky", "domain": "hdsky.me", "cookie": "uid=1&pass=2"}]

    def get_sites(self):
        return self.rows

    def get_indexer(self, domain):
        for row in self.rows:
            if str(row["domain"]) in str(domain):
                return row
        return None


class _FakeLegacyHelper:
    """模拟旧版 ``SiteHelper``：实例方法 + ORM 行 + 只有 list()。"""

    def __init__(self) -> None:
        self.rows = [_FakeSiteRow("hdsky", "https://hdsky.me", "uid=9")]

    def list(self):
        return self.rows


class TestSiteAccess(unittest.TestCase):
    """站点后端的取数路径。

    回归点：早先实现把**实例方法**当类方法调（``Helper.get_sites()``），
    少了 self 直接 TypeError 又被 except 吞掉，站点下拉永远为空。
    """

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._saved = list(sbzbjz._SITE_BACKENDS)

    def tearDown(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = self._saved

    def test_site_options_from_instance_method(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = [_FakeSitesHelper]
        self.plugin._site_name = "hdsky"
        options = self.plugin._site_options()
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]["value"], "hdsky")
        self.assertIn("hdsky.me", options[0]["title"])

    def test_current_site_always_present(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = [_FakeLegacyHelper]
        self.plugin._site_name = "未配置的站"
        values = [item["value"] for item in self.plugin._site_options()]
        self.assertEqual(values[0], "未配置的站")

    def test_cookie_found_by_domain_via_indexer(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = [_FakeSitesHelper]
        self.plugin._site_name = "随便写的站名"
        self.plugin._base_url = "https://hdsky.me"
        self.assertEqual(self.plugin._cookie_provider(), "uid=1&pass=2")

    def test_cookie_from_orm_list_by_name(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = [_FakeLegacyHelper]
        self.plugin._site_name = "hdsky"
        self.assertEqual(self.plugin._cookie_provider(), "uid=9")

    def test_explicit_cookie_wins(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = [_FakeSitesHelper]
        self.plugin._site_name = "hdsky"
        self.plugin._cookie = "manual=1"
        self.assertEqual(self.plugin._cookie_provider(), "manual=1")

    def test_derive_base_url(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = [_FakeLegacyHelper]
        self.assertEqual(self.plugin._derive_base_url("hdsky"), "https://hdsky.me")

    def test_degrades_without_any_backend(self) -> None:
        sbzbjz._SITE_BACKENDS[:] = []
        self.plugin._site_name = "hdsky"
        self.assertIsNone(self.plugin._cookie_provider())
        self.assertEqual(self.plugin._derive_base_url("hdsky"), "")
        self.assertEqual(
            [item["value"] for item in self.plugin._site_options()], ["hdsky"]
        )


class TestSchedule(unittest.TestCase):
    """调度回归：开奖在整点/半点附近浮动，不能写死 */30。"""

    # 用户实站截图里的开奖时间（时:分），全部要被覆盖
    REAL_DRAWS = [("08:32", 8, 32), ("16:51", 16, 51), ("17:24", 17, 24),
                  ("18:40", 18, 40), ("02:33", 2, 33), ("06:52", 6, 52)]

    def test_default_window_covers_all_real_draws(self) -> None:
        minutes = set(sbzbjz._draw_minutes(sbzbjz.DEFAULT_POLL_MINUTES,
                                           sbzbjz.DEFAULT_DRAW_WINDOW))
        for label, hour, minute in self.REAL_DRAWS:
            # 窗口闸门：开奖那一刻必须落在连续窗口内
            self.assertTrue(
                sbzbjz._in_draw_window(datetime(2026, 12, 5, hour, minute)),
                f"开奖 {label} 不在默认窗口内",
            )
            # 唤醒表：必须有一个不晚于开奖后 5 分钟的抓取点
            offsets = [((m - minute) % 60) for m in minutes]
            self.assertLessEqual(min(offsets), sbzbjz.DEFAULT_POLL_MINUTES,
                                 f"开奖 {label} 之后 5 分钟内无抓取点")

    def test_window_boundaries_and_outside(self) -> None:
        self.assertTrue(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 0)))
        self.assertTrue(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 30)))
        self.assertTrue(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 20)))  # 30-10
        self.assertTrue(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 40)))  # 30+10
        # 默认 ±10：11 分已在窗口外（旧默认 ±12 会误判为在内）
        self.assertFalse(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 19)))
        self.assertFalse(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 41)))
        self.assertFalse(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 15)))
        self.assertFalse(sbzbjz._in_draw_window(datetime(2026, 12, 5, 8, 45)))

    def test_draw_minutes_sorted_unique_and_bounded(self) -> None:
        for poll in (1, 3, 5, 10, 30):
            for window in (1, 5, 12, 15):
                minutes = sbzbjz._draw_minutes(poll, window)
                self.assertEqual(minutes, sorted(set(minutes)))
                self.assertTrue(all(0 <= m < 60 for m in minutes))
        self.assertEqual(sbzbjz._draw_minutes(1, 15), list(range(60)))
        self.assertEqual(sbzbjz._draw_minutes(5, 0), [0, 30])

    def test_legacy_fixed_cron_migrates_to_window(self) -> None:
        plugin = sbzbjz.Sbzbjz()
        plugin._apply_config({"cron": sbzbjz.LEGACY_CRON})
        self.assertEqual(plugin._cron, "")
        self.assertEqual(plugin._poll_minutes, sbzbjz.DEFAULT_POLL_MINUTES)
        self.assertEqual(plugin._draw_window, sbzbjz.DEFAULT_DRAW_WINDOW)

    def test_legacy_draw_window_12_migrates_to_new_default(self) -> None:
        """存量配置里的旧默认 ±12 视为未自定义，升级后落到新的 ±10。"""
        plugin = sbzbjz.Sbzbjz()
        plugin._apply_config({"draw_window": sbzbjz.LEGACY_DRAW_WINDOW})
        self.assertEqual(plugin._draw_window, sbzbjz.DEFAULT_DRAW_WINDOW)
        self.assertEqual(sbzbjz.DEFAULT_DRAW_WINDOW, 10)
        # 用户显式设置的非默认值（如 8）应原样保留
        plugin2 = sbzbjz.Sbzbjz()
        plugin2._apply_config({"draw_window": 8})
        self.assertEqual(plugin2._draw_window, 8)

    def test_custom_cron_kept_and_bounds_applied(self) -> None:
        plugin = sbzbjz.Sbzbjz()
        plugin._apply_config({
            "cron": "7,37 * * * *", "poll_minutes": 0, "draw_window": 999,
        })
        self.assertEqual(plugin._cron, "7,37 * * * *")
        self.assertEqual(plugin._poll_minutes, 1)
        self.assertEqual(plugin._draw_window, 15)

    def test_cron_tick_skips_outside_window_without_request(self) -> None:
        plugin = sbzbjz.Sbzbjz()
        plugin._enabled = True
        plugin._cron = ""
        plugin._run_round = lambda trigger="manual": {"called": True}  # type: ignore[method-assign]
        saved = sbzbjz._now
        try:
            sbzbjz._now = lambda: datetime(2026, 12, 5, 8, 15)  # type: ignore[assignment]
            out = plugin._cron_tick()
            self.assertTrue(out.get("skipped"))
            sbzbjz._now = lambda: datetime(2026, 12, 5, 8, 32)  # type: ignore[assignment]
            out = plugin._cron_tick()
            self.assertEqual(out, {"called": True})
        finally:
            sbzbjz._now = saved  # type: ignore[assignment]

    def test_service_uses_gate_and_custom_cron(self) -> None:
        saved_has_cron = sbzbjz._HAS_CRON
        saved_trigger = sbzbjz.CronTrigger
        class _FakeTrigger:
            def __init__(self, expr: str, timezone=None) -> None:
                if "bogus" in expr:
                    raise ValueError("invalid cron")
                self.expr = expr

            @classmethod
            def from_crontab(cls, expr: str, timezone=None) -> "_FakeTrigger":
                return cls(expr, timezone)
        try:
            sbzbjz._HAS_CRON = False
            self.assertEqual(sbzbjz.Sbzbjz().get_service(), [])
            sbzbjz._HAS_CRON = True
            sbzbjz.CronTrigger = _FakeTrigger  # type: ignore[assignment]
            plugin = sbzbjz.Sbzbjz()
            plugin._enabled = True
            service = plugin.get_service()
            self.assertEqual(len(service), 1)
            self.assertEqual(service[0]["func"].__name__, "_cron_tick")
            # 默认窗口调度的表达式必须是分钟网格，不再是 */30
            self.assertIn("* * * *", service[0]["trigger"].expr)
            self.assertNotIn("*/30", service[0]["trigger"].expr)
            plugin._cron = "7,37 * * * *"
            self.assertEqual(plugin.get_service()[0]["trigger"].expr, "7,37 * * * *")
            plugin._cron = "bogus cron expression"
            self.assertEqual(plugin.get_service(), [])
        finally:
            sbzbjz._HAS_CRON = saved_has_cron
            sbzbjz.CronTrigger = saved_trigger  # type: ignore[assignment]


class TestCatchupAndLayout(unittest.TestCase):
    """开奖窗口内的轮次不能被 bootstrap 长轮次吃掉；统计表必须列对齐。"""

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = _FakeClient()
        self.plugin._notify = False

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def test_cron_blocked_by_long_round_registers_catchup(self) -> None:
        p = self.plugin
        # 模拟 bootstrap 长轮次占锁
        p._running = True
        out = p._run_round("cron")
        self.assertFalse(out.get("ok"))
        self.assertIn("补跑", str(out.get("message")))
        self.assertTrue(p._catchup_pending, "定时轮次被挡必须登记补跑")

    def test_catchup_consumes_flag_when_it_gets_lock(self) -> None:
        p = self.plugin
        p._catchup_pending = True
        # 让它经过风控后尽早退出：禁用插件即可走 _finish(False)
        p._enabled = False
        p._run_round("catchup")
        self.assertFalse(p._catchup_pending, "补跑真正拿锁后应消费登记标志")
        self.assertEqual(p._last_result.get("trigger"), "catchup")

    def test_catchup_blocked_does_not_duplicate_flag(self) -> None:
        p = self.plugin
        p._running = True
        p._catchup_pending = True
        p._run_round("catchup")  # 被挡
        # 仍只有一条登记，没有新增（本测试只验证标志未被误清/误加）
        self.assertTrue(p._catchup_pending)

    def test_stop_service_clears_catchup_state(self) -> None:
        p = self.plugin
        p._catchup_pending = True
        p.stop_service()
        self.assertFalse(p._catchup_pending)
        self.assertIsNone(p._catchup_thread)

    def test_stat_tables_headers_and_cells_aligned(self) -> None:
        import re as _re
        elements = self.plugin.get_page()
        html = "\n".join(
            str(body.get("html") or "")
            for e in elements
            for body in e.get("content", [])
            if isinstance(body, dict)
        )
        tables = _re.findall(r"<table.*?</table>", html, flags=_re.S)
        self.assertEqual(len(tables), 2, "应有两个统计表")
        for table in tables:
            head = _re.search(r"<thead>(.*?)</thead>", table, flags=_re.S)
            body = _re.search(r"<tbody>(.*?)</tbody>", table, flags=_re.S)
            self.assertIsNotNone(head)
            self.assertIsNotNone(body)
            th_count = len(_re.findall(r"<th\b", head.group(1)))
            trs = _re.findall(r"<tr>(.*?)</tr>", body.group(1), flags=_re.S)
            self.assertGreater(len(trs), 0)
            for tr in trs:
                td_count = len(_re.findall(r"<td\b", tr))
                self.assertEqual(td_count, th_count,
                                 f"表头 {th_count} 列但数据行 {td_count} 列：{tr[:120]}")
        # 显式样式保证表头和数据用相同对齐方式
        self.assertIn("text-align:right", html)
        self.assertIn("text-align:left", html)


class TestSettleByHistory(unittest.TestCase):
    """结算主路径：按已采集的开奖结果离线判定输赢。

    旧版只认帖子里的「评分总和」，站点对输的注不写评分时永远判不出结果——
    72 笔下注 0 胜 0 负、全部「待开奖」就是这么来的。这里锁住新路径。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.plugin = sbzbjz.Sbzbjz()
        self.plugin._store = self.store
        self.plugin._notify = False

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_lose_settles_when_draw_differs(self) -> None:
        self.store.record_bet(101, dice.BAOZI, 1000, bet_text="豹子 1000")
        self.store.add_history(101, (1, 2, 3), dice.SHUNZI)
        settled = self.plugin._settle_by_history(self.store)
        self.assertEqual(settled, 1)
        self.assertEqual(self.store.thread_status(101), store.ST_SETTLED)
        day = self.store.day_snapshot()
        self.assertEqual(day["losses"], 1)
        self.assertEqual(day["profit"], -1000)

    def test_win_settles_with_official_payout(self) -> None:
        self.store.record_bet(102, dice.BAOZI, 1000, bet_text="豹子 1000")
        self.store.add_history(102, (6, 6, 6), dice.BAOZI)
        self.plugin._settle_by_history(self.store)
        day = self.store.day_snapshot()
        self.assertEqual(day["wins"], 1)
        # 豹子赔率 33（含本金口径）→ 净收益 = 1000 * (33 - 1)
        self.assertEqual(day["profit"], 32000)

    def test_give_up_bets_still_settle_offline(self) -> None:
        """已被判「放弃网络轮询」的积压注，也要能被离线结算清掉。"""
        self.store.record_bet(103, dice.BAOZI, 500, bet_text="豹子 500")
        self.store.record_settle_attempt(103, limit=1)  # 达到上限 → settle_give_up
        self.store.add_history(103, (1, 2, 4), dice.SHUNZI)
        self.assertEqual(self.store.pending_settle(), [])
        settled = self.plugin._settle_by_history(self.store)
        self.assertEqual(settled, 1)
        self.assertEqual(self.store.day_snapshot()["profit"], -500)

    def test_time_match_settles_when_tid_differs(self) -> None:
        """真机现象：下注帖 tid 与开奖 tid 不是一套编号，必须能按时间结算。"""
        self.store.record_bet(9001, dice.BAOZI, 1000, bet_text="豹子 1000")
        self.store.upsert_thread(9001, bet_at="2026-12-07T12:16:45+08:00")
        # 开奖记录的 tid 完全不同，但时间落在下注之后
        self.store.add_history(7777, (1, 2, 3), dice.SHUNZI, at="2026-12-07 12:28:37")
        settled = self.plugin._settle_by_time(self.store)
        self.assertEqual(settled, 1)
        self.assertEqual(self.store.thread_status(9001), store.ST_SETTLED)
        self.assertEqual(self.store.day_snapshot()["profit"], -1000)

    def test_time_match_accepts_other_draw_as_loss(self) -> None:
        """开了 other（既非顺子也非豹子）就必须判负，不能当「没有开奖」跳过。

        这是 0.2.33 的原始 bug：候选开奖只收了 shunzi/baozi，占 86% 的 other
        被过滤掉，一笔注要等到「下一次真开顺/豹」才算，常常隔几小时超过等待
        上限，于是几十笔永远挂在待开奖。
        """
        self.store.record_bet(9002, dice.BAOZI, 800, bet_text="豹子 800")
        self.store.upsert_thread(9002, bet_at="2026-12-06T10:34:34+08:00")
        self.store.add_history(6666, (2, 6, 6), dice.OTHER, at="2026-12-06 10:45:10")
        settled = self.plugin._settle_by_time(self.store)
        self.assertEqual(settled, 1)
        self.assertEqual(self.store.thread_status(9002), store.ST_SETTLED)
        self.assertEqual(self.store.day_snapshot()["losses"], 1)
        self.assertEqual(self.store.day_snapshot()["profit"], -800)

    def test_old_bet_without_draw_becomes_unresolved(self) -> None:
        """账龄超过 24h 仍没有对应开奖的注，要标「无法结算」而不是永远挂着。

        真机场景：插件停盘那几个小时没采集到开奖，那几轮下的注等不到结果。
        这类注必须从「待开奖」里摘出去，否则页面的待开奖数永远清不掉。
        关键约束：只摘出来，**不改盈亏、不写流水**。
        """
        self.store.record_bet(9003, dice.BAOZI, 700, bet_text="豹子 700")
        self.store.upsert_thread(9003, bet_at="2026-12-01T10:00:00+08:00")
        settled = self.plugin._settle_by_time(self.store)
        self.assertEqual(settled, 0)
        self.assertEqual(self.store.pending_settle(), [])
        self.assertEqual(int(self.store.summary().get("unresolved") or 0), 1)
        day = self.store.day_snapshot()
        self.assertEqual(day["wins"], 0)
        self.assertEqual(day["losses"], 0)
        self.assertEqual(day["profit"], 0)

    def test_settle_attributed_to_draw_time_not_now(self) -> None:
        """补结算几天前的旧注时，盈亏要落在开奖那天，不能全堆到「今日」。

        否则会出现「今日 14 笔却亏 2.9 万」这种自相矛盾的显示——笔数是今天的，
        亏损却是几天前的。
        """
        self.store.record_bet(9004, dice.BAOZI, 1000, bet_text="豹子 1000")
        self.store.upsert_thread(9004, bet_at="2026-12-01T10:00:00+08:00")
        self.store.add_history(9004, (1, 2, 4), dice.SHUNZI, at="2026-12-01 10:12:00")
        settled = self.plugin._settle_by_time(self.store)
        self.assertEqual(settled, 1)
        today = self.store.period_stats()["today"]
        self.assertEqual(int(today["profit"]), 0)
        self.assertEqual(int(today["losses"]), 0)

    def test_restamp_settle_ledger_moves_ts_to_bet_at(self) -> None:
        """旧版结算流水一律写「此刻」，补账后要把时间戳改回下注那天。"""
        self.store.record_bet(9005, dice.BAOZI, 500, bet_text="豹子 500")
        self.store.upsert_thread(9005, bet_at="2026-12-03T09:00:00+08:00")
        # 模拟旧数据：结算流水的时间戳是「今天」，不是下注那天
        self.store._append_ledger(
            {"kind": "settle", "tid": 9005, "result": "lose", "amount": -500}
        )
        today_before = self.store.period_stats()["today"]
        self.assertEqual(int(today_before["profit"]), -500)
        fixed = self.store.restamp_settle_ledger()
        self.assertEqual(fixed, 1)
        today_after = self.store.period_stats()["today"]
        self.assertEqual(int(today_after["profit"]), 0)

    def test_api_settle_reports_counts(self) -> None:
        """手动结算接口应立刻返回「结算几笔、待开奖 before→after」。"""
        self.store.record_bet(104, dice.BAOZI, 1000, bet_text="豹子 1000")
        self.store.add_history(104, (1, 2, 3), dice.SHUNZI)
        resp = self.plugin.api_settle()
        self.assertTrue(resp["success"], resp.get("message"))
        self.assertEqual(resp["data"]["settled"], 1)
        self.assertEqual(resp["data"]["pending_before"], 1)
        self.assertEqual(resp["data"]["pending_after"], 0)


class TestStoreNullSafety(unittest.TestCase):
    """轮次进行中保存配置会置空 self._store，不能因此崩溃（曾触发 'NoneType'.thread_status）。"""

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = _FakeClient()
        self.plugin._notify = False

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def test_run_round_graceful_when_store_none(self) -> None:
        p = self.plugin
        p._store = None
        p._client = None
        out = p._run_round("manual")
        self.assertFalse(out.get("ok"))
        self.assertIn("未初始化", str(out.get("message")))

    def test_run_round_snapshot_survives_store_nulled_mid_round(self) -> None:
        p = self.plugin
        orig = self.store.thread_status

        def null_then_status(tid: int) -> str | None:
            p._store = None  # 模拟并发保存配置把实例引用置空
            return orig(tid)

        self.store.thread_status = null_then_status  # type: ignore[assignment]
        try:
            p._run_round("manual")
        except Exception as exc:  # pragma: no cover - 失败时给出明确信息
            self.fail(f"轮次中途 store 被置空不应崩溃：{type(exc).__name__}: {exc}")
        self.assertIsNone(p._store, "前置条件：模拟确实把 self._store 置空了")
        self.assertIn("trigger", p._last_result or {})
        self.assertTrue(p._last_result.get("ok"), p._last_result)


class TestDrawTimeAndLabel(unittest.TestCase):
    """真实开奖时间要取自标题；结果标签只能是 顺子/豹子/大/小，绝不能是「其他」。"""

    def test_extract_draw_time(self) -> None:
        self.assertEqual(
            parsers.extract_draw_time("本轮开奖时间: 2026-12-05 12:55:36 【 小 3,1,1 】"),
            "2026-12-05 12:55:36",
        )
        self.assertIsNone(parsers.extract_draw_time("<html>没有时间</html>"))
        self.assertIsNone(parsers.extract_draw_time(""))

    def test_label_of_never_other(self) -> None:
        self.assertEqual(dice.label_of([1, 1, 3]), "小")
        self.assertEqual(dice.label_of([6, 4, 6]), "大")
        self.assertEqual(dice.label_of([4, 2, 3]), "顺子")
        self.assertEqual(dice.label_of([3, 2, 1]), "顺子")
        self.assertEqual(dice.label_of([6, 6, 6]), "豹子")
        self.assertEqual(dice.label_of([1, 5, 6]), "大")  # 和=12
        for roll in dice.enumerate_all():
            self.assertIn(dice.label_of(roll), ("顺子", "豹子", "大", "小"))


class _PagingClient:
    """page=0 才是第一页；第 3 页起为空。记录实际请求的页码。"""

    def __init__(self) -> None:
        self.pages: list[int] = []
        self.daily_count = 0

    def fetch_list(self, forumid: int, page: int = 0, **_k: object) -> str:
        self.pages.append(page)
        self.daily_count += 1
        if page >= 3:
            return ""
        tids = [page * 20 + i + 1 for i in range(20)]
        return "\n".join(
            f'<a href="?action=viewtopic&forumid=71&topicid={t}">'
            "本轮开奖时间: 2026-12-05 08:00:00</a>"
            for t in tids
        )

    def fetch_thread(self, tid: int, **_k: object) -> str:
        return "本轮开奖时间: 2026-12-05 08:00:00 【 小 1,1,3 】"


class TestPaging(unittest.TestCase):
    """列表必须从第 0 页（最新）开始翻，翻到空页就停，且样本补齐复用队列不再每轮重翻。"""

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.client = _PagingClient()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = self.client
        self.plugin._notify = False
        self.plugin._max_requests_per_day = 99999

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def test_discover_starts_at_page_zero_and_stops_at_empty(self) -> None:
        pairs = self.plugin._discover_tids(20, client=self.client)
        self.assertEqual(len(pairs), 60, "page0/1/2 各 20 帖 = 60 条")
        self.assertEqual(self.client.pages, [0, 1, 2, 3], "必须从 page=0 起翻，翻到空页即停")
        # 新契约：返回 (tid, forumid) 元组，发现 TID 时同时绑定所属板块。
        self.assertIsInstance(pairs[0], tuple)
        self.assertEqual(pairs[0][0], 1, "最新页（page0）的帖子应排在最前")
        self.assertEqual(pairs[0][1], 71, "forumid 应绑定为该帖所属板块（默认 71）")

    def test_bootstrap_reuses_backlog_without_refetching_list(self) -> None:
        p = self.plugin
        p._bootstrap_size = 250
        p._max_threads_per_round = 25
        # 三轮各啃 25 条；列表应在首轮翻一遍，之后从队列取，仅队列耗尽时才补翻收尾。
        for _ in range(4):
            r = p._run_round("bootstrap")
            if int(r.get("new_records") or 0) <= 0:
                break
        # 若无队列复用，4 轮会翻 4×4=16 页；复用后最多 2 次发现（首轮 + 收尾）= 8 页。
        self.assertLessEqual(len(self.client.pages), 8, f"实际翻页次数 {self.client.pages}")
        self.assertEqual(len(self.store.history()), 60, "三页 60 帖应全部解析落盘")


# ---------------------------------------------------------------------------
# 通知策略：默认只在中奖 / 出错时推，每轮建议不推
# ---------------------------------------------------------------------------


class TestNotifyPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.client = _FakeClient()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = self.client
        self.plugin._notify = True
        self.pushed: list[dict] = []
        self.plugin.post_message = lambda **kw: self.pushed.append(kw)

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def _arm_bet(self) -> None:
        """配好「会出手且有可回帖目标」的一轮。"""
        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888

    def test_default_scope_pushes_nothing_on_normal_round(self) -> None:
        """有建议、也真的下注了，但默认一条消息都不推。"""
        self._arm_bet()
        self.assertEqual(self.plugin._notify_scope, sbzbjz.NOTIFY_SCOPE_IMPORTANT)
        out = self.plugin._run_round("test")
        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(out["action"], strategy.ACTION_BET)
        self.assertEqual(len(self.client.replies), 1, "建议即下注：应当真的回帖")
        self.assertEqual(self.pushed, [], "常规轮次不该推送任何消息")

    def test_scope_all_pushes_round_notice(self) -> None:
        """显式要求「每轮都推建议」时才恢复旧行为。"""
        self._arm_bet()
        self.plugin._notify_scope = sbzbjz.NOTIFY_SCOPE_ALL
        out = self.plugin._run_round("test")
        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(len(self.pushed), 1)
        self.assertIn("建议", self.pushed[0]["text"])

    def test_win_pushes_but_lose_is_silent(self) -> None:
        self.store.record_bet(900, dice.BAOZI, 500, bet_text="豹子 500")
        self.store.record_bet(901, dice.SHUNZI, 500, bet_text="顺子 500")

        def fake_fetch(tid: int, page: int = 1, **_kwargs: object) -> str:
            self.client.daily_count += 1
            score = "+780" if tid == 900 else "-500"
            play = "豹子" if tid == 900 else "顺子"
            # 真实楼层形状：pid 锚点 + 下注正文 + 【评分】行。
            # 结算只认「含下注正文的那一楼」，所以假页面也必须长这样。
            return (
                f'<div><a href="x#pid{1081000 + tid}">#pid{1081000 + tid}</a>'
                f'<a href="userdetails.php?id=9">tester</a>'
                f'<div class="postcontent">{play} 500</div>'
                "<div>【评分】<br />2026-12-05 18:30:00 - aoqilajiao "
                f"{score} 评分理由:兑奖</div></div>"
            )

        self.client.fetch_thread = fake_fetch  # type: ignore[method-assign]
        settled = self.plugin._settle_pending(store=self.store, client=self.client)
        self.assertEqual(settled, 2)
        self.assertEqual(len(self.pushed), 1, "只有中奖那局该推")
        self.assertIn("中奖", self.pushed[0]["title"])
        self.assertIn("+780", self.pushed[0]["text"])

    def test_settle_pages_back_to_find_my_floor(self) -> None:
        """第一页只有 10 楼、找不到我们那条时，必须翻页去找。

        2026-12-05 的实站探针：
            结算探针 86296｜楼层 10 个｜含正文「baozi 958」的楼层 0 个｜
            「评分」出现 19 次
        评分出现 19 次说明帖子早开奖了，只是我们的回复在后面几页；
        只抓第一页就会永远报「待开奖」。
        """
        self.store.record_bet(900, dice.BAOZI, 500, bet_text="baozi 500")
        pages: list[int] = []

        first_page = (
            '<div><a href="?action=viewtopic&topicid=900&page=1">2</a>'
            '<a href="?action=viewtopic&topicid=900&page=2">3</a></div>'
            + "".join(
                f'<div><a href="x#pid200{i}">#pid200{i}</a>'
                f'<a href="userdetails.php?id={i}">u{i}</a>'
                '<div class="postcontent">baozi 100</div>'
                f"<div>【评分】 2026-12-05 18:0{i}:00 - bot -100 评分理由:兑奖</div></div>"
                for i in range(10)
            )
        )
        last_page = (
            '<div><a href="x#pid3001">#pid3001</a>'
            '<a href="userdetails.php?id=9">tester</a>'
            '<div class="postcontent">baozi 500</div>'
            "<div>【评分】 2026-12-05 18:20:00 - bot -500 评分理由:兑奖</div></div>"
        )

        def fake_fetch(tid: int, page: int = 0, **_kwargs: object) -> str:
            pages.append(page)
            return last_page if page == 2 else first_page

        self.client.fetch_thread = fake_fetch  # type: ignore[method-assign]
        settled = self.plugin._settle_pending(store=self.store, client=self.client)

        self.assertEqual(settled, 1, "必须翻到第 2 页找到自己那一楼再结算")
        self.assertEqual(pages[0], 0, "先抓第一页")
        self.assertIn(2, pages, "第一页命中不了就要往后翻")
        stats = self.store.period_stats()
        self.assertEqual(stats["today"]["losses"], 1)
        self.assertEqual(stats["today"]["pending"], 0)

    def test_error_notice_is_deduped(self) -> None:
        self.plugin._notify_error("站点返回 502")
        self.plugin._notify_error("站点返回 502")
        self.assertEqual(len(self.pushed), 1, "同一句错误半小时内只提醒一次")
        self.plugin._notify_error("Cookie 已失效")
        self.assertEqual(len(self.pushed), 2, "换了错误类型要立刻推")

    def test_notify_off_silences_everything(self) -> None:
        self.plugin._notify = False
        self.plugin._notify_error("站点返回 502")
        self.plugin._notify_win({"tid": 1, "play": dice.BAOZI, "bet": 500}, 780, store=self.store)
        self.assertEqual(self.pushed, [])


# ---------------------------------------------------------------------------
# 0.2.40 新增优化的回归用例
# ---------------------------------------------------------------------------


class TestV0240Enhancements(unittest.TestCase):
    """锁定 0.2.40 的六项增强：周期缓存、失败帖裁剪、脱敏强化、
    离线结算配额公平化、历史结算防误判、详情页明暗双主题契约。"""

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = _FakeClient()
        self.plugin._notify = False

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    # ---- 1) period_stats 缓存 -------------------------------------------------
    def test_period_stats_cache_hit(self) -> None:
        self.store.record_bet(2001, dice.BAOZI, 1000, bet_text="豹子 1000")
        first = self.store.period_stats()
        # 命中缓存：与首次结果相等
        second = self.store.period_stats()
        self.assertEqual(first, second)
        self.assertTrue(self.store._period_stats_cache is not None)
        self.assertEqual(int(first["today"]["bets"]), 1)
        self.assertEqual(int(first["today"]["staked"]), 1000)

    def test_period_stats_invalidates_on_write(self) -> None:
        self.store.record_bet(2002, dice.BAOZI, 500, bet_text="豹子 500")
        a = self.store.period_stats()
        self.assertEqual(int(a["today"]["bets"]), 1)
        # 写入新流水 -> 版本号递增 -> 缓存清空
        self.store.record_bet(2003, dice.SHUNZI, 500, bet_text="顺子 500")
        self.assertIsNone(self.store._period_stats_cache)
        b = self.store.period_stats()
        self.assertEqual(int(b["today"]["bets"]), 2)
        self.assertEqual(int(b["today"]["staked"]), 1000)

    def test_period_stats_returns_deep_copy(self) -> None:
        self.store.record_bet(2004, dice.BAOZI, 700, bet_text="豹子 700")
        out = self.store.period_stats()
        out["today"]["profit"] = 999999
        out["today"]["bets"] = 12345
        # 调用方就地改返回值，不能污染缓存 / 下一次的结果
        again = self.store.period_stats()
        self.assertNotEqual(int(again["today"]["bets"]), 12345)
        self.assertEqual(int(again["today"]["bets"]), 1)
        self.assertEqual(int(again["today"]["profit"]), 0)

    # ---- 2) _trim_threads：失败帖封顶、已提交永不裁剪 -------------------------
    def test_trim_caps_failed_threads(self) -> None:
        cap = store.MAX_FAILED_THREADS
        # 造 (cap + 30) 条解析失败帖
        for i in range(cap + 30):
            self.store.upsert_thread(
                100000 + i,
                status=store.ST_FAILED,
                updated_at=f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}",
            )
        failed = [
            v for v in self.store._state["threads"].values()
            if v.get("status") == store.ST_FAILED
        ]
        self.assertLessEqual(len(failed), cap, "失败帖必须封顶到 MAX_FAILED_THREADS")
        self.assertEqual(cap, 200)

    def test_trim_never_prunes_submitted(self) -> None:
        # 造超过 MAX_THREADS 总量的已提交帖（金融安全，一条都不能丢）
        total = store.MAX_THREADS + 50
        for i in range(total):
            self.store.upsert_thread(
                200000 + i,
                status=store.ST_SUBMITTED,
                bet_at=f"2026-12-01T00:{i % 60:02d}:00",
            )
        submitted = [
            v for v in self.store._state["threads"].values()
            if v.get("status") == store.ST_SUBMITTED
        ]
        self.assertEqual(len(submitted), total, "已提交帖永不裁剪")

    # ---- 3) mask() 打码 -------------------------------------------------------
    def test_mask_sensitive_fields(self) -> None:
        cases = [
            ("cdb_auth=abc123def456;", "abc123def456"),
            ("c_secure_pass: zzz999888777", "zzz999888777"),
            ("token=deadbeefcafe11", "deadbeefcafe11"),
            ("cookie: secretcookievalue", "secretcookievalue"),
        ]
        for raw, secret in cases:
            masked = sb_client.mask(raw)
            self.assertNotIn(secret, masked, f"{raw!r} 的敏感值未被打码：{masked!r}")
            self.assertIn("***", masked)

    def test_mask_keeps_normal_chinese_and_tid(self) -> None:
        text = "本轮开奖时间: 2026-12-05 06:41:15 【 大 2,3,4 】 tid=86303 豹子"
        masked = sb_client.mask(text)
        self.assertIn("86303", masked, "普通 tid 不能被误伤")
        self.assertIn("豹子", masked, "普通中文不能被误伤")
        self.assertIn("本轮开奖时间", masked)

    # ---- 4) 离线结算不占用网络补结算配额 -------------------------------------
    def test_offline_settle_does_not_consume_net_quota(self) -> None:
        # 造 SETTLE_MAX_PER_ROUND + 4 笔押宝子的注
        n = sbzbjz.SETTLE_MAX_PER_ROUND + 4
        for i in range(n):
            self.store.record_bet(5000 + i, dice.BAOZI, 500, bet_text="豹子 500")
        # 全部都能按已采集开奖历史离线结算（开其他 → 判负）
        for i in range(n):
            self.store.add_history(5000 + i, (1, 2, 3), dice.SHUNZI)
        net_calls: list[int] = []

        def fake_fetch(tid: int, *args: object, **kwargs: object) -> str:
            net_calls.append(tid)
            return ""

        self.plugin._client.fetch_thread = fake_fetch  # type: ignore[method-assign]
        total = self.plugin._settle_pending(store=self.store, client=self.plugin._client)
        # 离线结算全部 n 笔，且因为已全部离线圈结算，网络路径无待结算可抓
        self.assertEqual(total, n)
        self.assertEqual(net_calls, [], "离线能结算的注不应再去发网络请求")
        self.assertEqual(int(self.store.period_stats()["today"]["pending"]), 0)

    # ---- 5) _settle_by_history 历史开奖时间早于 bet_at 不误结算 --------------
    def test_settle_by_history_skips_draw_before_bet(self) -> None:
        self.store.record_bet(6001, dice.BAOZI, 1000, bet_text="豹子 1000")
        # 下注在 12:10，历史里同 tid 的开奖时间却是 09:00（远古同名 tid）
        self.store.upsert_thread(6001, bet_at="2026-12-07T12:10:00+08:00")
        self.store.add_history(
            6001, (6, 6, 6), dice.BAOZI, at="2026-12-07 09:00:00"
        )
        settled = self.plugin._settle_by_history(self.store)
        self.assertEqual(settled, 0, "开奖时间早于下注时间必须跳过，不能误结算")
        self.assertEqual(self.store.thread_status(6001), store.ST_SUBMITTED)
        self.assertEqual(int(self.store.period_stats()["today"]["profit"]), 0)

    # ---- 6) build_page / get_page V3 契约 ------------------------------------
    def _page_html(self, elements: list[dict]) -> str:
        parts: list[str] = []
        for card in elements:
            for body in card.get("content", []):
                if isinstance(body, dict):
                    parts.append(str(body.get("html") or ""))
                    parts.append(str(body.get("text") or ""))
        return "\n".join(parts)

    def _assert_v3_contract(self, elements: list[dict]) -> str:
        import re as _re

        self.assertIsInstance(elements, list)
        self.assertGreater(len(elements), 0)
        # 全顶层 VCard
        for e in elements:
            self.assertEqual(e["component"], "VCard")
        html = self._page_html(elements)
        # 无 <style>/<svg>/<script>
        for bad in ("<style", "<svg", "<script"):
            self.assertNotIn(bad, html.lower(), f"页面不应包含 {bad}")
        # 恰好 2 张表格
        tables = _re.findall(r"<table.*?</table>", html, flags=_re.S)
        self.assertEqual(len(tables), 2, "应恰好有两张统计表")
        for table in tables:
            head = _re.search(r"<thead>(.*?)</thead>", table, flags=_re.S)
            body = _re.search(r"<tbody>(.*?)</tbody>", table, flags=_re.S)
            self.assertIsNotNone(head)
            self.assertIsNotNone(body)
            th_count = len(_re.findall(r"<th\b", head.group(1)))
            for tr in _re.findall(r"<tr>(.*?)</tr>", body.group(1), flags=_re.S):
                self.assertEqual(len(_re.findall(r"<td\b", tr)), th_count)
        return html

    def test_build_page_empty_state(self) -> None:
        elements = self.plugin.get_page()
        html = self._assert_v3_contract(elements)
        self.assertIn("暂无开奖记录", html)

    def test_build_page_rich_state(self) -> None:
        # 账户
        self.store.set_profile("SkyPlayer", 128450.5, "128,450.5")
        # 丰富历史：顺子 / 豹子 / 普通（大小）混合，25 期
        rolls = [
            ((1, 2, 3), dice.SHUNZI), ((6, 6, 6), dice.BAOZI),
            ((2, 6, 5), dice.OTHER), ((4, 5, 6), dice.SHUNZI),
            ((1, 1, 1), dice.BAOZI), ((3, 3, 2), dice.OTHER),
            ((2, 3, 4), dice.SHUNZI), ((5, 5, 5), dice.BAOZI),
            ((6, 2, 1), dice.OTHER), ((3, 4, 5), dice.SHUNZI),
            ((2, 2, 2), dice.BAOZI), ((4, 6, 1), dice.OTHER),
            ((1, 2, 3), dice.SHUNZI), ((3, 3, 3), dice.BAOZI),
            ((5, 1, 2), dice.OTHER), ((4, 5, 6), dice.SHUNZI),
            ((6, 6, 1), dice.OTHER), ((1, 1, 2), dice.OTHER),
            ((2, 3, 4), dice.SHUNZI), ((5, 2, 6), dice.OTHER),
            ((4, 4, 4), dice.BAOZI), ((1, 3, 5), dice.OTHER),
            ((2, 4, 6), dice.OTHER), ((3, 4, 5), dice.SHUNZI),
            ((6, 1, 4), dice.OTHER),
        ]
        base = 7000
        for idx, (roll, play) in enumerate(rolls):
            self.store.add_history(
                base + idx, roll, play,
                at=f"2026-12-07 {(idx // 6 + 8):02d}:{(idx * 7) % 60:02d}:00",
            )
        # 顺子漏 10 期 → 触发下注建议（无顺子出现在最近窗口）
        for i in range(10):
            self.store.add_history(
                8000 + i, (2, 6, 5), dice.OTHER,
                at=f"2026-12-07 {(18 + i // 6):02d}:{(i * 5) % 60:02d}:00",
            )
        # 周期战绩（今日/本周/本月/年度 有盈有亏）
        self.store._state["day"].update(
            {"wins": 3, "losses": 2, "profit": 4200, "bets": 5}
        )
        # 一笔待结算
        self.store.record_bet(9001, dice.BAOZI, 800, bet_text="豹子 800")
        history = self.store.history()
        summary = strategy.summarize(history, self.plugin._window)
        # 构造本轮建议（含 play_name / amount / reason / expected_net）
        self.plugin._last_result = {
            "suggestion": strategy.suggest(
                history,
                window=self.plugin._window,
                miss_threshold={dice.BAOZI: 9999},  # 只让顺子可能触发
                min_bet=500, max_bet=1000, min_sample=20,
                rand_int=lambda a, b: 888,
            ),
            "notice": "本轮已按建议执行",
        }
        elements = self.plugin.get_page()
        html = self._assert_v3_contract(elements)
        # 真骰子点阵存在（title="N"）
        self.assertIn('title="1"', html)
        # 走势条存在（左旧 → 右新图例）
        self.assertIn("左旧", html)
        self.assertIn("顺子", html)
        self.assertIn("豹子", html)

    def test_build_page_halted_risk_state(self) -> None:
        self.store.halt_day("连续失败 5 次")
        elements = self.plugin.get_page()
        html = self._assert_v3_contract(elements)
        self.assertIn("当日已停止", html)

    def test_build_page_escapes_dynamic_html(self) -> None:
        # 用户名含 HTML 特殊字符，必须被转义（不出现裸标签）
        self.store.set_profile("<b>坏名字</b>", 100.0, "100.0")
        elements = self.plugin.get_page()
        html = self._page_html(elements)
        self.assertNotIn("<b>坏名字</b>", html)
        self.assertIn("&lt;b&gt;", html)

    # ---- 7) record_settle 幂等：同一 TID 重复结算不重复累加盈亏 --------------
    def test_record_settle_is_idempotent(self) -> None:
        """连续两次对同一 TID 调用 record_settle，盈亏与流水只能记一次。

        结算有三条路径（离线/网络/轮末扫描）可能对同一笔注各跑一次；若
        没有幂等闸门，同一笔输赢会被重复记进 totals、ledger、day，账面翻倍。
        """
        self.store.record_bet(12001, dice.BAOZI, 1000, bet_text="豹子 1000")
        before = self.store.totals_snapshot()
        # 第一次结算：赢 +500
        self.store.record_settle(12001, "win", 500)
        after_first = self.store.totals_snapshot()
        self.assertEqual(int(after_first["profit"]), int(before["profit"]) + 500)
        self.assertEqual(self.store.thread_status(12001), store.ST_SETTLED)
        # 第二次结算同一 TID（同样结果 / 甚至换成输）：必须被幂等闸门拦下
        self.store.record_settle(12001, "win", 500)
        self.store.record_settle(12001, "lose", -1000)
        after_second = self.store.totals_snapshot()
        self.assertEqual(
            int(after_second["profit"]), int(after_first["profit"]),
            "重复结算不得再次累加盈亏",
        )
        # 流水里该 TID 的结算记录只应有一条
        settle_rows = [
            e for e in self.store._state["ledger"]
            if e.get("kind") == "settle" and int(e.get("tid") or 0) == 12001
        ]
        self.assertEqual(len(settle_rows), 1, "重复结算不得重复写入结算流水")
        # 状态仍是第一次结算的结果（win / +500），未被第二次覆盖
        thread = self.store.get_thread(12001) or {}
        self.assertEqual(thread.get("settle"), "win")
        self.assertEqual(int(thread.get("settle_amount") or 0), 500)


# ---------------------------------------------------------------------------
# 多板块支持：TID 发现时必须绑定其真实所属板块，forumid 要穿透到 fetch_thread
# ---------------------------------------------------------------------------


class _MultiForumClient:
    """模拟「板块 71 空、板块 72 有一个骰子帖」的多板块站点。

    关键：记录每次 fetch_thread 调用时**实际传入**的 forumid，用来验证多板块
    修复后请求被发往帖子真实所属的板块，而不是无脑用第一个配置板块。
    """

    def __init__(self) -> None:
        self.daily_count = 0
        #: tid -> 抓详情时传入的 forumid（后写覆盖，多次抓也只关心最后一次）
        self.thread_forumids: dict[int, int] = {}
        #: (forumid, page) 抓列表的调用序列
        self.list_calls: list[tuple[int, int]] = []

    def fetch_list(self, forumid: int, page: int = 0, **_k: object) -> str:
        self.daily_count += 1
        self.list_calls.append((int(forumid), int(page)))
        # 板块 71 没有骰子帖（空页）；板块 72 第 0 页有帖子 9001，其余页空。
        if int(forumid) == 72 and int(page) == 0:
            return (
                "<tr><td>"
                '<a href="forums.php?action=viewtopic&forumid=72&topicid=9001">'
                "本轮开奖时间: 2026-12-05 09:00:00</a>"
                "</td></tr>"
            )
        return ""

    def fetch_thread(self, tid: int, page: int = 0, **kwargs: object) -> str:
        self.daily_count += 1
        fid = int(kwargs.get("forumid") or 0)
        self.thread_forumids[int(tid)] = fid
        # 已开奖帖子：带骰子结果，供扫描正常解析落盘。
        return "本轮开奖时间: 2026-12-05 08:00:00 【 小 1,1,3 】"

    def fetch_home(self, **_k: object) -> str:
        self.daily_count += 1
        return "欢迎回来"

    def reset_daily(self) -> None:
        self.daily_count = 0


class TestMultiForumSupport(unittest.TestCase):
    """锁定多板块修复：``forumids=[71, 72]`` 时，72 板块帖子的 forumid 必须
    正确穿透到 ``fetch_thread``，不能退化成第一个配置板块（71）。"""

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.client = _MultiForumClient()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = self.client
        self.plugin._notify = False
        # 显式配置两个板块：71 在前、72 在后。若还写死 forumids[0]，
        # 抓 72 板块的帖子就会错发到 71，正是本用例要抓的回归点。
        self.plugin._forumids = [71, 72]
        # 不进入样本补齐：直接走 _discover_tids 增量发现路径。
        self.plugin._bootstrap_size = 0
        self.plugin._max_pages = 2
        self.plugin._max_threads_per_round = 10
        self.plugin._max_requests_per_day = 99999

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def test_discover_binds_forumid_to_each_tid(self) -> None:
        """_discover_tids 必须为 72 板块的帖子绑定 (tid, 72) 而非 (tid, 71)。"""
        pairs = self.plugin._discover_tids(2, client=self.client)
        self.assertIn((9001, 72), pairs, f"发现结果应绑定真实板块 72，实际：{pairs}")
        # 71 板块为空，不该出现 forumid=71 的条目
        self.assertFalse(
            any(fid == 71 for _tid, fid in pairs),
            f"71 板块无帖子，不该产生 forumid=71 的发现项：{pairs}",
        )

    def test_forumid_penetrates_to_fetch_thread(self) -> None:
        """配置 forumids=[71,72] 时，72 板块的帖子抓详情必须传 forumid=72。"""
        self.plugin._run_round("test")
        self.assertIn(
            9001,
            self.client.thread_forumids,
            "72 板块的帖子 9001 应当被抓取详情",
        )
        self.assertEqual(
            self.client.thread_forumids[9001],
            72,
            "抓 9001 详情时必须用其真实所属板块 forumid=72（不能退回 71）",
        )
        # 列表页确实遍历到了 72 板块
        self.assertIn((72, 0), self.client.list_calls, "列表页应遍历到板块 72")


class TestV0242ThreadUnavailable(unittest.TestCase):
    """v0.2.42：回帖命中「锁定/无权」自动换帖、不误记失败、成功清旧错误。"""

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)
        self.store.load()
        self.client = _FakeClient()
        self.plugin._enabled = True
        self.plugin._store = self.store
        self.plugin._client = self.client
        self.plugin._notify = False

    def tearDown(self) -> None:
        self.plugin.stop_service()
        self._tmp.cleanup()

    def test_is_thread_unavailable_markers(self) -> None:
        """锁定/无权 → 可换帖；网络/解析错误 → 不可换帖（否则会乱往别的帖子里回）。"""
        self.assertTrue(
            sb_client.is_thread_unavailable("站点拒绝（命中「主题已被锁定」）：…")
        )
        self.assertTrue(sb_client.is_thread_unavailable("该主题已被锁定，无法回复"))
        self.assertTrue(sb_client.is_thread_unavailable("无权回复"))
        self.assertFalse(
            sb_client.is_thread_unavailable("重试 5 次仍失败：请求超时"),
            "网络故障不属于「帖子不可用」，不能拿来换帖",
        )
        self.assertFalse(
            sb_client.is_thread_unavailable("未确认：正文只出现在编辑框里"),
            "未确认不属于「帖子不可用」",
        )

    def test_store_mark_bet_blocked_and_clear_error(self) -> None:
        """标记幂等；clear_error 只清提示、不碰连续失败计数。"""
        self.assertFalse(self.store.is_bet_blocked(999))
        self.store.mark_bet_blocked(999, "主题已被锁定", forumid=71)
        self.assertTrue(self.store.is_bet_blocked(999))
        # 幂等：重复标记不出错
        self.store.mark_bet_blocked(999, "主题已被锁定", forumid=71)
        self.assertTrue(self.store.is_bet_blocked(999))

        self.store.record_error("回帖被拒 tid=1：主题已被锁定")
        self.assertIn("主题已被锁定", self.store.summary().get("last_error", ""))
        before = self.store.summary()["consecutive_failures"]
        self.store.clear_error()
        self.assertEqual(self.store.summary().get("last_error"), "")
        self.assertEqual(
            self.store.summary()["consecutive_failures"],
            before,
            "clear_error 只清提示，不应改动连续失败计数",
        )

    def test_all_candidates_locked_yields_only_unavailable_not_failure(self) -> None:
        """候选帖全部锁定 → only_unavailable=True；不记失败、并标记该帖不可回。"""
        self.client.reply_response_by_tid[888] = (
            '<td class="text"><b>对不起</b><br />该主题已被锁定，无法回复。</td>'
        )
        self.client.pending_tid = 888
        fail_before = self.store.summary()["consecutive_failures"]

        sent, _tid, _fid, verdict, only_unavailable = (
            self.plugin._reply_bet_with_fallback(
                "豹子 500", 888, 71, [888], {888: 71}, self.store, self.client
            )
        )

        self.assertFalse(sent, f"全锁帖不应下注成功，verdict={verdict}")
        self.assertTrue(
            only_unavailable, f"全部锁帖应判 only_unavailable=True，verdict={verdict}"
        )
        self.assertTrue(self.store.is_bet_blocked(888), "被锁帖应被标记不可回")
        self.assertEqual(
            self.store.summary()["consecutive_failures"],
            fail_before,
            "帖子锁定属于「无开放帖」而非故障，不得计入连续失败",
        )

    def test_pick_open_target_skips_blocked(self) -> None:
        """唯一开放帖已被标记不可回时，_pick_open_target 应返回 (0, 0)。"""
        self.client.pending_tid = 888
        self.store.mark_bet_blocked(888, "主题已被锁定", forumid=71)
        tid, fid = self.plugin._pick_open_target(self.client)
        self.assertEqual((tid, fid), (0, 0), "唯一开放帖已标记不可回，应返回 0,0")

    def test_successful_bet_clears_stale_error(self) -> None:
        """一次新的成功下注应清掉「回帖被拒·主题已被锁定」这类已恢复旧错误。"""
        self.store.record_error("回帖被拒 tid=86752：主题已被锁定")

        self.plugin._cookie = "cdb_sid=test123"
        self.plugin._miss_threshold = {dice.SHUNZI: 0, dice.BAOZI: 0}
        self.plugin._min_sample = 1
        self.plugin._min_bet = 500
        self.plugin._max_bet = 500
        self.client.pending_tid = 888

        out = self.plugin._run_round("test")

        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(len(out["bets"]), 1)
        self.assertEqual(
            self.store.summary().get("last_error"),
            "",
            "成功下注后应清掉旧的 last_error，面板不再挂着已恢复的错误",
        )


class TestV0243MaxPagesCap(unittest.TestCase):
    """0.2.43：列表页翻页默认与硬上限都收到 4（提速轮次、降低开奖滞后）。

    真机实测每页约 40 秒（受站点限速），翻 10 页光列表就 7 分钟、一轮 11 分钟，
    导致开奖数据滞后一小时。本用例锁定：默认=4、写入旧配置 10 自动夹到 4、
    表单默认值同步为 4。
    """

    def setUp(self) -> None:
        self.plugin = sbzbjz.Sbzbjz()

    def tearDown(self) -> None:
        self.plugin.stop_service()

    def test_default_max_pages_is_4(self) -> None:
        """未配置时默认翻页为 4。"""
        self.assertEqual(self.plugin._max_pages, 4)

    def test_apply_config_clamps_10_to_4(self) -> None:
        """旧配置里填 10 会被硬上限夹到 4，无需用户手动改。"""
        self.plugin._apply_config({"max_pages": 10})
        self.assertEqual(self.plugin._max_pages, 4)

    def test_apply_config_keeps_smaller_value(self) -> None:
        """小于 4 的合法值（如 3）原样保留。"""
        self.plugin._apply_config({"max_pages": 3})
        self.assertEqual(self.plugin._max_pages, 3)

    def test_apply_config_empty_uses_default_4(self) -> None:
        """完全不给 max_pages 时落到默认 4。"""
        self.plugin._apply_config({})
        self.assertEqual(self.plugin._max_pages, 4)

    def test_form_default_matches_4(self) -> None:
        """表单里 max_pages 的默认值也必须是 4，避免 UI 与实现不一致。"""
        _form, default = self.plugin.get_form()
        self.assertEqual(default.get("max_pages"), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)

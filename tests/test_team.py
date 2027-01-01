import datetime as dt
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from etfpulse import config as C
from etfpulse import engine as engine_mod
from etfpulse import feishu, net, team
from etfpulse.flow import Bar, Base, DayData
from etfpulse.quotes import Quote

DAYS = ["2026-12-%02d" % d for d in (9, 10, 11, 14, 15, 16)]


def day_data(bars):
    """bars: {分钟: (倍数, 成交额, 涨跌)}，基准量固定 100 万份。"""
    ref = Base({m: 20 for m in range(575, 901, 5)}, {m: 1e6 for m in range(575, 901, 5)})
    d = DayData(Base(), ref)
    d.five = {m: Bar(r * 1e6, amt, 4.0, 4.0 + 0.01 * way) for m, (r, amt, way) in bars.items()}
    return d


def sse_row(code, day, wan):
    return {"STAT_DATE": day, "SEC_CODE": code, "TOT_VOL": str(wan)}


def quote(t, volume, amount, price=4.0):
    return Quote("510300", "测试", t, price, 4.0, 4.0, 4.1, 3.9, volume, amount)


class FakeExchanges:
    """按日期给出份额：第 i 天每只 ETF 为 100 亿份 + i × step 亿份；价格 4 元。"""

    def __init__(self, step=1.0, days=DAYS, sz=True):
        self.step, self.days, self.sz, self.calls = step, days, sz, []

    def wan(self, day):
        return (100 + self.step * DAYS.index(day)) * 1e4

    def __call__(self, url, referer="", *args):
        self.calls.append(url)
        if "sse.com.cn" in url:
            day = url[-10:]
            rows = [sse_row(c, day, self.wan(day)) for c in team.SH] if day in self.days else []
            return json.dumps({"result": rows})
        if "szse.cn" in url:
            code = url.split("txtDm=")[1][:6]
            start, end = url.split("txtStart=")[1][:10], url.split("txtEnd=")[1][:10]
            days = [d for d in self.days if start <= d <= end and (self.sz or d != DAYS[-1])]
            return json.dumps([{"data": [{"size_date": d, "fund_code": code,
                                          "current_size": format(self.wan(d), ",.2f")} for d in days]}])
        return "/*x*/\n=(" + json.dumps([{"day": d, "close": "4.000"} for d in DAYS]) + ");"


class SurgeTest(unittest.TestCase):
    now = dt.datetime(2026, 12, 16, 10, 20, 20)

    def test_only_surging_bars_count(self):
        s = team.surge({"510300": day_data({600: (3, 60e8, 1), 605: (2.4, 90e8, 1), 610: (9, 2e7, 1)}),
                        "510050": day_data({615: (2.5, 50e8, -1)})})
        self.assertEqual((s.total, s.signed, s.last), (110e8, 10e8, 615))

    def test_direction_needs_both_signs(self):
        self.assertEqual(team.direction(1, 5), 1)
        self.assertEqual(team.direction(-1, -5), -1)
        self.assertEqual(team.direction(1, -5), 0)
        self.assertEqual(team.direction(1, None), 0)
        self.assertEqual(team.direction(0, 5), 0)

    def test_levels_fire_once_and_skip_to_highest(self):
        s = team.surge({"510300": day_data({615: (5, 250e8, -1)})})
        e = team.surge_event(s, -30e8, 0, self.now)
        self.assertEqual((e["level"], e["kind"], e["side"], e["review"]), (200, "疑似卖出", "卖出", False))
        self.assertIsNone(team.surge_event(s, -30e8, 200, self.now))
        self.assertIsNone(team.surge_event(team.surge({}), None, 0, self.now))
        self.assertEqual(team.surge_event(s, 30e8, 100, self.now)["kind"], "大额异动")

    def test_old_bar_is_review(self):
        s = team.surge({"510300": day_data({600: (5, 250e8, 1)})})
        self.assertTrue(team.surge_event(s, 1, 0, self.now)["review"])

    def test_off_hours_or_future_bar_is_review(self):
        s = team.surge({"510300": day_data({895: (5, 250e8, 1)})})
        # 午夜 00:00 遇到前一日尾盘线（lag 为大负数）以及收盘后非交易时段，都不应实时提醒
        self.assertTrue(team.surge_event(s, 1, 0, dt.datetime(2026, 12, 17, 0, 0, 43))["review"])
        self.assertTrue(team.surge_event(s, 1, 0, dt.datetime(2026, 12, 16, 15, 2, 0))["review"])
        self.assertTrue(team.surge_event(s, 1, 0, dt.datetime(2026, 12, 16, 10, 0, 0))["review"])


class ClockTest(unittest.TestCase):
    """机器在任何时区，交易时段都按北京时间判断。"""

    def setUp(self):
        old = os.environ.get("TZ")

        def restore():
            os.environ.pop("TZ", None)
            if old is not None:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)

    def zone(self, name):
        os.environ["TZ"] = name
        time.tzset()

    def test_now_and_session_ignore_machine_zone(self):
        opening = dt.datetime(2026, 12, 29, 1, 30, 5, tzinfo=dt.timezone.utc)  # 北京 9:30:05，美东前一晚 20:30:05
        for name in ("America/New_York", "Asia/Shanghai", "UTC"):
            self.zone(name)
            with mock.patch.object(C._dt, "datetime", wraps=dt.datetime) as clock:
                clock.now = lambda tz=None: opening.astimezone(tz)
                now = C.now()
            self.assertEqual(now, dt.datetime(2026, 12, 29, 9, 30, 5))
            self.assertTrue(C.active(now))
            self.assertFalse(C.active(now - dt.timedelta(minutes=1)))

    def test_card_shows_local_time(self):
        self.zone("America/New_York")
        self.assertEqual(C.both_clocks("2026-12-29 09:30:05"), "北京时间 2026-12-29 09:30:05（本地 12-28 20:30 EST）")
        self.assertEqual(C.both_clocks("2026-07-01 09:30:05"), "北京时间 2026-07-01 09:30:05（本地 06-30 21:30 EDT）")
        self.zone("Asia/Shanghai")
        self.assertEqual(C.both_clocks("2026-12-29 09:30:05"), "北京时间 2026-12-29 09:30:05")


class LiveTest(unittest.TestCase):
    def test_partial_bar_never_overcounts_and_official_bar_wins(self):
        live = team.Live()
        t = dt.datetime(2026, 12, 16, 10, 19, 58)
        live.feed({"510300": quote(t, 100e6, 4e8)}, t)
        t += dt.timedelta(seconds=5)   # 10:20:03 才看到新一根的起点，之前那几秒不算
        live.feed({"510300": quote(t, 110e6, 44e7)}, t)
        t += dt.timedelta(seconds=60)
        live.feed({"510300": quote(t, 115e6, 46e7, 4.02)}, t)
        self.assertEqual(live.bars["510300"], {625: Bar(5e6, 2e7, 4.0, 4.02)})
        live.bars["510300"][625] = Bar(5e6, 50e8, 4.0, 4.02)
        self.assertEqual(team.surge({"510300": day_data({})}, live).total, 50e8)
        self.assertEqual(team.surge({"510300": day_data({625: (6, 60e8, 1)})}, live).total, 60e8)
        live.feed({}, t + dt.timedelta(days=1))
        self.assertEqual(live.bars, {})

    def test_stale_day_live_bars_ignored_by_surge(self):
        live = team.Live()
        t = dt.datetime(2026, 12, 16, 14, 50, 3)
        live.feed({"510300": quote(t, 1e9, 4e9)}, t)
        live.feed({"510300": quote(t + dt.timedelta(seconds=30), 1e9 + 5e6, 4e9 + 200e8, 4.02)}, t + dt.timedelta(seconds=30))
        self.assertEqual(team.surge({"510300": day_data({})}, live, dt.date(2026, 12, 16)).total, 200e8)
        self.assertEqual(team.surge({"510300": day_data({})}, live, dt.date(2026, 12, 17)).total, 0.0)

    def test_stale_quote_ignored(self):
        live = team.Live()
        t = dt.datetime(2026, 12, 16, 10, 20, 0)
        self.assertEqual(live.feed({"510300": quote(t, 1e6, 4e6)}, t + dt.timedelta(minutes=2)), 0)


class ParseTest(unittest.TestCase):
    """2026-12-25 两家交易所的真实返回（只留用到的部分）。"""

    def test_sse(self):
        text = ('{"result":[{"STAT_DATE":"2026-12-25","ETF_TYPE":"单市","SEC_CODE":"510010","NUM":"1",'
                '"SEC_NAME":"治理ETF","TOT_VOL":"12652.44"},{"STAT_DATE":"2026-12-25","ETF_TYPE":"单市",'
                '"SEC_CODE":"510050","NUM":"5","SEC_NAME":"50ETF","TOT_VOL":"2677566.68"}]}')
        self.assertEqual(team.parse_sse(text, "2026-12-25"), {"510050": 26775666800.0})
        self.assertEqual(team.parse_sse(text, "2026-12-28"), {})
        self.assertEqual(team.parse_sse('{"result":[]}', "2026-12-28"), {})

    def test_szse(self):
        text = ('[{"metadata":{"pagecount":1},"data":[{"size_date":"2026-12-25","fund_code":"159919",'
                '"security_short_name":"沪深300ETF嘉实","current_size":"2,125,101.66"},'
                '{"size_date":"2026-12-28","fund_code":"159919  ",'  # 真实返回里就带空格
                '"security_short_name":"沪深300ETF嘉实","current_size":"2,129,781.66"}]}]')
        self.assertEqual(team.parse_szse(text, "159919"), {"2026-12-25": 21251016600.0, "2026-12-28": 21297816600.0})
        self.assertEqual(team.parse_szse(text, "159915"), {})


class SharesTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def test_net_and_reload(self):
        s = team.Shares(self.dir)
        self.assertTrue(s.refresh(DAYS, FakeExchanges(step=-1)))
        table = team.Shares(self.dir).days(DAYS)
        self.assertEqual([x["date"] for x in table], DAYS[:0:-1])
        self.assertTrue(all(x["complete"] for x in table))
        self.assertAlmostEqual(table[0]["funds"]["510300"], -4e8)  # 少 1 亿份 × 4 元
        self.assertAlmostEqual(team.trend(table, DAYS[-1]), -4e8 * 22 * 3)
        again = FakeExchanges()
        self.assertFalse(s.refresh(DAYS, again))
        self.assertEqual(again.calls, [])  # 不缺数据就不联网

    def test_split_is_not_a_purchase(self):
        s = team.Shares(self.dir)
        s.refresh(DAYS, FakeExchanges(step=0))
        s.shares[DAYS[-1]]["510300"] *= 2
        s.closes[DAYS[-1]]["510300"] /= 2
        d = s.days(DAYS)[0]
        self.assertEqual((d["net"], d["missing"], d["complete"]), (0, ["510300"], True))

    def test_one_bad_source_does_not_block_the_other(self):
        good = FakeExchanges()

        def get(url, *a):
            if "sse.com.cn" in url:
                raise net.FetchError("HTTP 500")
            return good(url)
        s = team.Shares(self.dir)
        s.refresh(DAYS, get)
        self.assertEqual(s.lacks(DAYS[0], C.ETF_CODES), team.SH)


class EngineTeamTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.clock = dt.datetime(2026, 12, 16, 10, 0, 0)
        p = mock.patch.object(C, "now", lambda: self.clock)
        p.start()
        self.addCleanup(p.stop)
        self.sent = []

    def engine(self, **kw):
        e = engine_mod.Engine(self.dir, notifier=lambda ev: self.sent.extend(ev), **kw)
        self.addCleanup(e.stop)
        e._calendar = lambda: DAYS
        return e

    def shares(self, e, source):
        refresh = team.Shares.refresh
        with mock.patch.object(team.Shares, "refresh", lambda s, days: refresh(s, days, source)):
            e._shares()

    def test_shanghai_first_then_both(self):
        self.clock = dt.datetime(2026, 12, 16, 22, 20, 0)
        e = self.engine()
        self.shares(e, FakeExchanges(days=DAYS[:-1]))
        self.assertEqual(self.sent, [])  # 当天还没公布
        self.shares(e, FakeExchanges(sz=False))
        self.shares(e, FakeExchanges(sz=False))
        self.assertEqual([(x["kind"], x["partial"], x["alert"]) for x in self.sent], [("份额净申购", True, True)])
        self.assertIn("深市待公布", self.sent[0]["detail"])
        again = self.engine()  # 重启后接着等深市，不重复发沪市
        self.shares(again, FakeExchanges(sz=False))
        self.assertEqual(len(self.sent), 1)
        self.clock = dt.datetime(2026, 12, 17, 8, 0, 0)
        self.shares(again, FakeExchanges())
        self.shares(again, FakeExchanges())
        self.assertEqual([x["partial"] for x in self.sent], [True, False])
        self.assertAlmostEqual(self.sent[1]["amount"], 4e8 * 22)
        past = self.sent[1]["card"]["past"]  # 卡片上“最近几日合计”的柱子：从早到晚，日期各不相同
        self.assertEqual(past[-1], ["12-16", self.sent[1]["amount"] / 1e8])
        self.assertEqual([d for d, _ in past], sorted({d for d, _ in past}))
        self.assertGreater(len(past), 1)
        chart = feishu.card(dict(self.sent[1], group="team"))["elements"][-2]["chart_spec"]
        self.assertEqual([v["n"] for v in chart["data"][0]["values"]], [d for d, _ in past])

    def test_intraday_alert_once_per_level_across_restart(self):
        e = self.engine()
        self.shares(e, FakeExchanges(days=DAYS[:-1]))
        self.clock = dt.datetime(2026, 12, 16, 10, 20, 20)

        def minutes(eng, amount):
            eng.flow.roll(self.clock)
            eng._seed_last_seen(self.clock.date())
            eng.flow.funds["510300"].data = day_data({620: (5, amount, 1)})
            eng.flow.funds["510300"].loaded_at = C.sec(self.clock)
            with mock.patch.object(eng.flow, "update_recent", lambda code, now: None), \
                    mock.patch.object(eng.flow, "load", lambda code, now: None):
                eng._minutes(history=False)
        minutes(e, 90e8)
        self.assertEqual([x for x in self.sent if x["group"] == "team"], [])
        minutes(e, 120e8)
        again = self.engine()
        minutes(again, 150e8)
        self.clock += dt.timedelta(minutes=1)
        minutes(again, 210e8)
        got = [(x["kind"], x["level"]) for x in self.sent if x["group"] == "team"]
        self.assertEqual(got, [("疑似买入", 100), ("疑似买入", 200)])

    def watch(self, e, quotes_by_code):
        with mock.patch.object(engine_mod.quotes, "fetch_sina", lambda: quotes_by_code), \
                mock.patch.object(engine_mod.quotes, "fetch_qq", lambda: {}):
            e._watch()

    def test_alert_before_the_bar_completes(self):
        e = self.engine()
        self.shares(e, FakeExchanges(days=DAYS[:-1]))
        self.clock = dt.datetime(2026, 12, 16, 10, 20, 2)
        e.flow.roll(self.clock)
        e.flow.funds["510300"].data = day_data({})
        self.watch(e, {"510300": quote(self.clock, 1e9, 4e9)})
        self.clock += dt.timedelta(seconds=30)
        self.watch(e, {"510300": quote(self.clock, 1e9 + 2.4e6, 4e9 + 120e8, 4.01)})
        self.assertEqual(self.sent, [])  # 量还没到 2.5 倍
        self.clock += dt.timedelta(seconds=30)
        for _ in range(2):
            self.watch(e, {"510300": quote(self.clock, 1e9 + 2.6e6, 4e9 + 130e8, 4.01)})
        self.assertEqual([(x["kind"], x["level"], x["time"][11:]) for x in self.sent], [("疑似买入", 100, "10:21:02")])
        self.assertIn("截至 10:21", self.sent[0]["detail"])

    def test_midnight_rollover_does_not_replay_previous_day_live_bars(self):
        e = self.engine()
        self.shares(e, FakeExchanges(days=DAYS[:-1]))
        # 12-16 盘中累计放量 130 亿（越过 100 亿档）
        self.clock = dt.datetime(2026, 12, 16, 14, 50, 2)
        e.flow.roll(self.clock)
        e.flow.funds["510300"].data = day_data({})
        self.watch(e, {"510300": quote(self.clock, 1e9, 4e9)})
        self.clock += dt.timedelta(seconds=30)
        self.watch(e, {"510300": quote(self.clock, 1e9 + 3e6, 4e9 + 130e8, 4.02)})
        self.assertEqual(len(self.sent), 1)
        # 跨到次日 00:00:43，非交易时段 _minutes 换日并重建基准，不应复用昨日 live.bars 误报
        self.clock = dt.datetime(2026, 12, 17, 0, 0, 43)
        with mock.patch.object(e.flow, "load", lambda code, now: day_data({}) if code == "510300" else None):
            e._minutes(history=True)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(e.live.bars, {})
        self.assertEqual(e.view()["team"]["total"], 0.0)
        # 次日盘中首次越过 100 亿仍能正常提醒（未被午夜误报占掉档位）
        self.clock = dt.datetime(2026, 12, 17, 10, 20, 2)
        self.watch(e, {"510300": quote(self.clock, 1e9, 4e9)})
        self.clock += dt.timedelta(seconds=30)
        self.watch(e, {"510300": quote(self.clock, 1e9 + 3e6, 4e9 + 110e8, 4.02)})
        self.assertEqual([(x["time"][:10], x["level"]) for x in self.sent], [("2026-12-16", 100), ("2026-12-17", 100)])

    def test_outage_notice_once_and_recovery(self):
        f = feishu.Feishu("https://open.feishu.cn/x")
        pushed = []
        f.push = lambda cards: pushed.extend(c["header"]["title"]["content"] for c in cards)
        e = self.engine(feishu=f)
        e.live_ok = time.time() - 200
        old = {"510300": quote(self.clock - dt.timedelta(days=1), 1e9, 4e9)}
        self.watch(e, old)  # 休市日的旧报价不算中断
        self.assertEqual(pushed, [])
        self.watch(e, {})
        self.watch(e, {})
        self.watch(e, {"510300": quote(self.clock, 1e9, 4e9)})
        self.assertEqual(pushed, ["国家队动向 · 行情中断", "国家队动向 · 行情已恢复"])

    def test_holiday_goes_to_rest(self):
        e = self.engine()
        ran = []
        e._run = lambda slot, job: ran.append(slot)
        old = {c: Quote(c, "测试", self.clock - dt.timedelta(days=1), 1, 1, 1, 1, 1) for c in C.ETF_CODES + C.INDEX_CODES}
        with mock.patch.object(engine_mod.quotes, "snapshot", lambda pool: old):
            e._quotes()
        self.assertEqual(e.error, "今日休市")
        e.tick()
        self.assertEqual(e.phase, "rest")
        self.assertGreater(e.due[0], time.time() + 1000)
        new = {c: Quote(c, "测试", self.clock, 1, 1, 1, 1, 1) for c in old}
        with mock.patch.object(engine_mod.quotes, "snapshot", lambda pool: new):
            e._quotes()  # 误判后能恢复
        self.assertTrue(e._live(self.clock))


class FeishuTest(unittest.TestCase):
    URL = "https://open.feishu.cn/open-apis/bot/v2/hook/not-a-real-token"

    def test_signature_matches_documented_algorithm(self):
        # 独立计算：printf '' | openssl dgst -sha256 -hmac $'1599360473\ntest' -binary | base64
        self.assertEqual(feishu.signature("test", 1599360473), "NVcdmaRhTlOqmXksontxmKEP4AYWAMD5VOczwSqarks=")

    def test_retry_then_success_and_error_hides_url(self):
        f = feishu.Feishu(self.URL, "s")
        with mock.patch.object(net, "post_json", side_effect=[{"code": 9499, "msg": "x"}, {"code": 0}]) as p, \
                mock.patch("builtins.print"):
            self.assertTrue(f.send({"msg_type": "text"}, waits=(0,)))
            self.assertIn("sign", p.call_args[0][1])
        with mock.patch.object(net, "post_json", return_value={"code": 19021, "msg": "sign match fail"}), \
                mock.patch("builtins.print"):
            self.assertFalse(f.send({}, waits=()))
        self.assertIn("19021", f.error)
        self.assertNotIn("token", f.error)

    def test_only_team_events_are_pushed(self):
        f = feishu.Feishu(self.URL)
        sent = []
        f.send = lambda body: sent.append(body)
        base = {"time": "2026-12-16 10:00:00", "detail": "d", "side": "卖出", "amount": 2e10, "kind": "疑似卖出",
                "card": {"fields": [["截至", "10:00"]], "title": "放量最多的 ETF", "rows": [["甲", "9.0 亿元", -1, 9.0]], "note": "n"}}
        f.batch([dict(base, group="etf"), dict(base, group="team")])
        for _ in range(100):
            if sent:
                break
            time.sleep(0.01)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["card"]["header"]["template"], "green")
        self.assertIn("疑似卖出 200 亿元", sent[0]["card"]["header"]["title"]["content"])

    def test_push_host_whitelist(self):
        for url in ("http://open.feishu.cn/x", "https://evil.example/x", "https://open.feishu.cn@evil.example/"):
            with self.assertRaises(net.FetchError):
                net.post_json(url, {})


if __name__ == "__main__":
    unittest.main()

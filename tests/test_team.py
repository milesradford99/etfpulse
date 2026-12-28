import datetime as dt
import json
import tempfile
import time
import unittest
from unittest import mock

from etfpulse import config as C
from etfpulse import engine as engine_mod
from etfpulse import feishu, net, team
from etfpulse.flow import Bar, Base, DayData

DAYS = ["2026-12-%02d" % d for d in (9, 10, 11, 14, 15, 16)]


def day_data(bars):
    """bars: {分钟: (倍数, 成交额, 涨跌)}，基准量固定 100 万份。"""
    ref = Base({m: 20 for m in range(575, 901, 5)}, {m: 1e6 for m in range(575, 901, 5)})
    d = DayData(Base(), ref)
    d.five = {m: Bar(r * 1e6, amt, 4.0, 4.0 + 0.01 * way) for m, (r, amt, way) in bars.items()}
    return d


def sse_row(code, day, wan):
    return {"STAT_DATE": day, "SEC_CODE": code, "TOT_VOL": str(wan)}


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
                '"security_short_name":"沪深300ETF嘉实","current_size":"2,125,101.66"}]}]')
        self.assertEqual(team.parse_szse(text, "159919"), {"2026-12-25": 21251016600.0})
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

    def test_low_power_waits_for_five_minute_bar(self):
        e = self.engine(low_power=True)
        e.flow.roll(self.clock)
        f = e.flow.funds["510300"]
        f.data = day_data({})
        f.data.last_five = 620
        self.assertEqual(e._minute_wait(dt.datetime(2026, 12, 16, 10, 20, 20)), 295)
        self.assertEqual(e._minute_wait(dt.datetime(2026, 12, 16, 10, 25, 20)), 55)  # 10:25 那根还没出来

    def test_holiday_goes_to_rest(self):
        from etfpulse.quotes import Quote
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
        base = {"time": "2026-12-16 10:00:00", "detail": "d", "side": "卖出", "amount": 2e10, "kind": "疑似卖出"}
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

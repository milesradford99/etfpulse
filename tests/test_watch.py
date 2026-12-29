"""自选：代码和时区、报价解析、ATR、信号、合并推送、配置文件、卡片。全部用假数据，不联网。"""
import contextlib
import datetime as dt
import io
import json
import os
import stat
import tempfile
import unittest
from unittest import mock

from etfpulse import book, cards, cli, market, net, news, watch
from etfpulse import engine as engine_mod
from etfpulse import config as C
from etfpulse.book import Book, Item
from etfpulse.market import Bar, Day, Tick

from helpers import fixture, trading_days

DAY = dt.date(2026, 12, 16)
SH, HK, US = "sh601857", "hk00700", "usAAPL"


def bars(n=60, price=100.0, swing=2.0, end=DAY - dt.timedelta(days=1)):
    """收盘价不变、每天振幅固定的日线：ATR 正好等于 swing。"""
    return [Bar(d.isoformat(), price, price, price + swing / 2, price - swing / 2) for d in trading_days(end, n)]


def tick(code=SH, price=100.0, prev=100.0, at=dt.datetime(2026, 12, 16, 10, 0), **kw):
    kw = dict({"high": max(price, prev), "low": min(price, prev), "volume": 1000.0}, **kw)
    return Tick(code, kw.pop("name", code), kw.pop("type", "股票"), at, price, prev, prev, feed=code, **kw)


def flat(code=SH, volume=100.0, price=100.0, upto=None):
    """每分钟成交量相同的一天。"""
    n = len(market.SLOTS[market.market_of(code).key])
    upto = n if upto is None else upto
    return Day([price if i < upto else None for i in range(n)], [volume * (i + 1) if i < upto else None for i in range(n)])


def kinds(events):
    return [e["kind"] for e in events]


class MarketTest(unittest.TestCase):
    def test_normalize(self):
        for text, code in (("601857", "sh601857"), ("001289", "sz001289"), ("510300", "sh510300"), ("159919", "sz159919"),
                           ("SH000300", "sh000300"), ("700.hk", "hk00700"), ("700", "hk00700"), ("00700.HK", "hk00700"), ("aapl", "usAAPL"),
                           ("AAPL.US", "usAAPL"), ("HSI", "hkHSI"), ("SPX", "us.INX"), ("usAAPL", "usAAPL"), ("hk00700", "hk00700")):
            self.assertEqual(market.normalize(text), code, text)
        for bad in ("", "foo!", "6018571"):
            with self.assertRaises(ValueError):
                market.normalize(bad)

    def test_daylight_saving(self):
        us = market.MARKETS["US"]
        winter = market.local(us, dt.datetime(2026, 12, 16, 22, 30))
        summer = market.local(us, dt.datetime(2026, 7, 15, 21, 30))
        self.assertEqual((winter.hour, winter.minute, winter.day), (9, 30, 16))
        self.assertEqual((summer.hour, summer.minute, summer.day), (9, 30, 15))

    def test_slot(self):
        a, hk = market.MARKETS["A"], market.MARKETS["HK"]
        at = lambda h, m: dt.datetime(2026, 12, 16, h, m)
        self.assertEqual(market.slot(a, at(9, 30)), 0)
        self.assertEqual(market.slot(a, at(13, 0)), 120)
        self.assertEqual(market.slot(a, at(15, 0)), 239)
        self.assertIsNone(market.slot(a, at(12, 0)))
        self.assertIsNone(market.slot(a, at(15, 1)))
        self.assertIsNone(market.slot(hk, at(12, 30)))
        self.assertIsNotNone(market.slot(hk, at(15, 59)))

    def test_ticks(self):
        text = fixture("qq_watch.txt")
        t = market.parse_ticks(text)
        self.assertEqual(sorted(t), sorted(["sh601857", "sh510300", "sh000300", "hk00700", "hkHSI", "usAAPL", "us.INX"]))
        self.assertEqual([t[c].type for c in ("sh601857", "sh510300", "sh000300", "hkHSI", "us.INX")], ["股票", "ETF", "指数", "指数", "指数"])
        self.assertGreater(t["sh601857"].limit_up, t["sh601857"].prev * 1.09)
        self.assertEqual(t["hk00700"].limit_up, 0)
        self.assertAlmostEqual(t["sh510300"].iopv / t["sh510300"].price, 1, 1)
        self.assertTrue(t["usAAPL"].feed.startswith("usAAPL."))
        self.assertFalse(t["sh601857"].halted)
        # 停牌：第 40 个字段是 S
        line = [x for x in text.split(";") if "sh601857" in x][0].split("~")
        line[40] = "S"
        self.assertTrue(market.parse_ticks("~".join(line) + ";")["sh601857"].halted)
        named = text.replace("~苹果~", "~标普500ETF-Vanguard~")
        self.assertEqual(market.parse_ticks(named)["usAAPL"].name, "标普500ETF")
        self.assertEqual(market.parse_ticks('v_usZZZZ="";v_pv_none_match="1";'), {})

    def test_hong_kong_uses_real_time_feed(self):
        with mock.patch.object(net, "get", return_value="") as get:
            market.fetch_ticks([HK, SH])
        self.assertIn("r_hk00700,sh601857", get.call_args[0][0])

    def test_daily_and_minutes(self):
        text = json.dumps({"data": {SH: {"qfqday": [["2026-12-15", "10", "11", "12", "9", "5"], ["2026-12-16", "0", "0", "0", "0", "0"]]}}})
        self.assertEqual(market.parse_daily(text, SH), [Bar("2026-12-15", 10, 11, 12, 9)])
        rows = ["0930 10.0 5 50", "0931 10.1 20 200", "0934 10.2 50 500"]
        d = market.parse_minutes(json.dumps({"data": {SH: {"data": [{"date": "20261215", "data": rows}]}}}), SH)["2026-12-15"]
        self.assertEqual(d.prices[:5], [10.1, 10.1, 10.1, 10.2, None])
        self.assertEqual(d.volumes[:5], [20, 20, 20, 50, None])


class RuleTest(unittest.TestCase):
    def setUp(self):
        self.item = Item(SH, "中国石油", "all")
        self.lv = watch.levels(bars(), "2026-12-16", 100.0)

    def found(self, t, item=None, day=None, base=(), i=60, fired=(), **kw):
        return [x.key for x in watch.detect(item or self.item, t, self.lv, day, list(base), i, set(fired), **kw)]

    def test_wilder_atr(self):
        self.assertAlmostEqual(watch.wilder_atr(bars(30)), 2.0)
        rows = bars(15) + [Bar("2026-12-16", 100, 100, 108, 92)]      # 最后一天真实波幅 16
        self.assertAlmostEqual(watch.wilder_atr(rows), (2 * 13 + 16) / 14)
        gap = bars(15) + [Bar("2026-12-16", 110, 110, 111, 109)]      # 跳空也算进真实波幅
        self.assertAlmostEqual(watch.wilder_atr(gap), (2 * 13 + 11) / 14)
        self.assertIsNone(watch.wilder_atr(bars(14)))

    def test_levels_ignore_today_and_follow_dividends(self):
        rows = bars() + [Bar("2026-12-16", 100, 150, 200, 50)]
        self.assertEqual(watch.levels(rows, "2026-12-16", 100.0)[:3], self.lv[:3])
        half = watch.levels(rows, "2026-12-16", 50.0)                  # 除权后昨收减半
        self.assertEqual([round(v, 6) for v in half[:3]], [1.0, 50.5, 49.5])
        self.assertIsNone(watch.levels(bars(10), "2026-12-16", 100.0))

    def test_atr_steps(self):
        self.assertEqual(self.found(tick(price=100.9)), [])
        self.assertEqual(self.found(tick(price=103.1)), ["atr/1.5/1", "high"])
        self.assertEqual(self.found(tick(price=96.9)), ["atr/1.5/-1", "low"])
        self.assertEqual(self.found(tick(price=105.1), fired=["high"]), ["atr/2.5/1"])

    def test_market_driven_moves_are_separate(self):
        low = tick(price=96.9)                                          # 跌 3.1%，1.55 倍 ATR
        self.assertEqual(self.found(low, index=-0.005), ["atr/1.5/-1", "low"])     # 扣掉后仍有 1.3 倍
        self.assertEqual(self.found(low, index=-0.02), ["tide/1.5/-1", "low"])     # 扣掉后 0.55 倍
        self.assertEqual(self.found(low, index=0.02), ["atr/1.5/-1", "low"])       # 大盘在涨，更是自己在跌
        self.assertEqual(self.found(tick(price=96.9, type="指数"), index=-0.02), ["atr/1.5/-1", "low"])
        text = watch.detect(self.item, low, self.lv, None, [], 60, set(), -0.035)[0].detail
        self.assertIn("沪深300 -3.50%，扣掉后并没有跌", text)

    def test_small_positions_only_get_big_moves(self):
        self.assertEqual(self.found(tick(price=103.1), small=True), [])
        self.assertEqual(self.found(tick(price=105.1), small=True), ["atr/2.5/1"])
        self.assertEqual(self.found(tick(price=100.5, iopv=99.0), small=True), [])
        item = Item(SH, "", "all", above=(103.0,))
        self.assertEqual(self.found(tick(price=103.1, limit_up=103.1), item, small=True), ["above/103", "up"])

    def test_break_needs_quiet_days(self):
        rows = bars()
        rows[-2] = rows[-2]._replace(high=102)      # 前天刚创过新高
        self.lv = watch.levels(rows, "2026-12-16", 100.0)
        self.assertNotIn("high", self.found(tick(price=102.5)))

    def test_key_items_only_get_prices_and_limits(self):
        item = Item(SH, "中国石油", "key", above=(103.0,), below=(97.0,))
        self.assertEqual(self.found(tick(price=103.1), item), ["above/103"])
        self.assertEqual(self.found(tick(price=96.9), item), ["below/97"])
        self.assertEqual(self.found(tick(price=104, prev=103.5, low=103.2), item), [])       # 昨天就在上面，不算上穿
        self.assertEqual(self.found(tick(price=103.1, prev=103.5, low=102), item), ["above/103"])   # 跌下去又回来
        self.assertEqual(self.found(tick(price=110, limit_up=110.0, limit_down=90.0), Item(SH, "", "key")), ["up"])
        self.assertEqual(self.found(tick(price=109, limit_up=110.0, limit_down=90.0), Item(SH, "", "key"), fired=["up"]), ["up-open"])

    def test_surge_needs_volume_and_move(self):
        base = [flat().volumes] * 3
        today = flat(upto=56)
        for j in range(56, 61):
            today.volumes[j], today.prices[j] = today.volumes[55] + 400 * (j - 55), 100.8
        self.assertEqual(self.found(tick(price=100.8), day=today, base=base), ["surge/1/quiet"])       # 当天才涨 0.4 倍 ATR，只记录
        self.assertEqual(self.found(tick(price=100.8), day=today, base=base, fired=["surge/1/quiet"]), [])
        strong = dict(t=tick(price=100.8, prev=98.7), day=today, base=base)                            # 当天涨 1.05 倍，提醒
        self.assertEqual(self.found(fired=["surge/1/quiet"], **strong), ["surge/1"])
        self.assertEqual(self.found(fired=["surge/1"], **strong), [])
        self.assertEqual(self.found(tick(price=100.8), day=today, base=base, fired=["surge/1"]), [])   # 提醒过就不再记录
        self.assertEqual(self.found(tick(price=100.8, prev=103.5), day=today, base=base), ["surge/1/quiet"])   # 当天在跌，方向相反
        self.assertEqual(self.found(small=True, **strong), [])
        self.assertEqual(self.found(tick(price=100.2), day=today, base=base), [])             # 量够，价格没动
        self.assertEqual(self.found(tick(price=100.8), day=today, base=base[:2]), [])         # 基准不足 3 天
        self.assertEqual(self.found(tick(price=100.8, type="指数"), day=today, base=base), [])
        self.assertEqual(self.found(tick(price=100.8), day=flat(upto=61), base=base), [])     # 价格动了，量不够

    def test_etf_premium(self):
        self.assertEqual(self.found(tick(price=100.5, iopv=99.0)), ["premium/1"])
        self.assertEqual(self.found(tick(price=100.5, iopv=100.2)), [])


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.now = dt.datetime(2026, 12, 16, 10, 0, 5)
        self.price = {}
        self.extra = {}
        self.asked = []
        self.notices = []
        self.events = []
        for name, f in (("fetch_ticks", self.ticks), ("fetch_daily", lambda t: bars()), ("fetch_minutes", self.minutes),
                        ("fetch_notices", lambda codes: (list(self.notices), [])), ("fetch_events", lambda codes, a, b: (list(self.events), []))):
            p = mock.patch.object(news if name in ("fetch_notices", "fetch_events") else market, name, f)
            p.start()
            self.addCleanup(p.stop)

    def ticks(self, codes):
        self.asked.append(list(codes))
        out = {}
        for c in codes:
            at = market.local(market.market_of(c), self.now)
            out[c] = tick(c, self.price.get(c, 100.0), at=self.extra.get(c, {}).get("at", at),
                          **{k: v for k, v in self.extra.get(c, {}).items() if k != "at"})
        return out

    def minutes(self, t):
        return {d.isoformat(): flat(t.code) for d in trading_days(DAY - dt.timedelta(days=1), 4)}

    def watcher(self, *codes, alerts="all"):
        with open(os.path.join(self.dir.name, "watchlist.json"), "w", encoding="utf-8") as f:
            json.dump({"items": [{"code": c, "name": "名" + c, "alerts": alerts} for c in codes]}, f)
        return watch.Watcher(self.dir.name)

    def step(self, w, minutes=1, **price):
        self.now += dt.timedelta(minutes=minutes)
        self.price.update(price)
        return w.poll(self.now)

    def test_first_look_is_review_then_live_once(self):
        w = self.watcher(SH, "sh601288")
        self.price[SH] = 103.2
        first = w.poll(self.now)
        self.assertEqual([(e["kind"], e["review"]) for e in first], [("涨超 1.5 倍 ATR", True), ("创 20 日新高", True)])
        self.assertEqual(self.step(w), [])
        live = self.step(w, sh601288=96.8)
        self.assertEqual([(e["name"], e["kind"], e["review"]) for e in live],
                         [("名sh601288", "跌超 1.5 倍 ATR", False), ("名sh601288", "创 20 日新低", False)])
        self.assertEqual(kinds(self.step(w, sh601288=94.8)), ["跌超 2.5 倍 ATR"])
        self.assertEqual(self.step(w, sh601288=96.8), [])          # 回到 1.5 倍不再补报
        again = watch.Watcher(self.dir.name)                       # 重启后不重复
        self.assertEqual(self.step(again), [])

    def test_many_items_after_late_start(self):
        """每轮只准备 6 只的历史数据，后备好的也要算复盘；盘后启动时等备齐才发小结。"""
        codes = ["sh6000%02d" % i for i in range(10, 24)]
        self.price = {c: 103.2 for c in codes}
        w = self.watcher(*codes)
        events = w.poll(self.now) + self.step(w) + self.step(w) + self.step(w)
        self.assertEqual({e["code"] for e in events}, set(codes))
        self.assertEqual({e["review"] for e in events}, {True})
        self.now = dt.datetime(2026, 12, 16, 15, 4)
        w = watch.Watcher(self.dir.name)
        self.assertEqual([len(w.poll(self.now)) for _ in range(4)], [0, 0, 1, 0])
        self.assertTrue(all(w.shot(c, []).atr for c in codes))

    def test_halt_and_resume(self):
        w = self.watcher(SH, alerts="key")
        w.poll(self.now)
        self.extra[SH] = {"halted": True}
        self.assertEqual(kinds(self.step(w)), ["停牌"])
        self.assertEqual(self.step(w), [])
        self.extra[SH] = {}
        self.assertEqual(kinds(self.step(w)), ["复牌"])

    def test_only_open_markets_are_polled(self):
        w = self.watcher(SH, HK, US)
        w.poll(self.now)
        self.step(w)
        self.assertEqual(self.asked[-1], [SH, HK, "sh000300", "hkHSI"])     # 北京时间上午，美股没开；带上开着的市场的大盘
        self.now = dt.datetime(2026, 12, 16, 22, 45)
        self.step(w)
        self.assertEqual(self.asked[-1], [US, "us.INX"])
        n = len(self.asked)
        w.state["summed"] = {"A": "2026-12-19", "HK": "2026-12-19", "US": "2026-12-18"}
        self.now = dt.datetime(2026, 12, 19, 10, 0)                # 周六不联网
        self.step(w)
        self.assertEqual(len(self.asked), n)

    def test_holiday_stops_polling(self):
        w = self.watcher(SH)
        self.extra[SH] = {"at": dt.datetime(2026, 12, 15, 15, 0)}
        self.assertEqual(w.poll(self.now), [])
        self.assertEqual(w.holiday, {"A": "2026-12-16"})
        n = len(self.asked)
        self.step(w)
        self.assertEqual(len(self.asked), n)

    def test_merge_urgent_and_many(self):
        w = self.watcher(SH, "sh601288", "sh601998")
        w.poll(self.now)

        def flush(events, clock):
            w.hold(events)
            return [c["header"]["title"]["content"] for c in w.flush(self.now, clock)]
        T = lambda code, key, urgent=False: w._event(code, code, watch.Trigger(key, key, 1, "x", urgent), self.now, "2026-12-16")
        self.assertEqual(flush([T(SH, "a"), T(SH, "b")], 1000), ["sh601857 100｜a，b"])
        self.assertEqual(flush([T(SH, "c")], 1100), [])                          # 5 分钟内先攒着
        self.assertEqual(flush([T(SH, "d", True)], 1110), ["sh601857 100｜c，d"])  # 紧急的带着一起发
        self.assertEqual(flush([T(SH, "e")], 1200), [])
        self.assertEqual(flush([], 1411), ["sh601857 100｜e"])
        self.assertEqual(flush([T(c, "f") for c in (SH, "sh601288", "sh601998")], 9999), ["自选 3 只同时异动"])

    def test_closing_summary_once(self):
        w = self.watcher(SH, HK)
        w.poll(self.now)
        self.now = dt.datetime(2026, 12, 16, 15, 4)
        self.extra[SH] = {"at": dt.datetime(2026, 12, 16, 15, 0)}
        done = w.poll(self.now)
        self.assertEqual(kinds(done), ["A 股收盘小结"])
        w.hold(done)
        self.assertEqual([c["header"]["title"]["content"] for c in w.flush(self.now, 0)], ["A 股收盘｜自选 1 只"])
        self.assertEqual(self.step(w), [])

    def test_history_failure_keeps_price_alerts(self):
        w = self.watcher(SH)
        with mock.patch.object(market, "fetch_daily", side_effect=net.FetchError("x")):
            self.extra[SH] = {"limit_up": 110.0, "limit_down": 90.0}
            w.poll(self.now)
            self.assertEqual(kinds(self.step(w, sh601857=110.0)), ["涨停"])
            w.hold([w._event(SH, SH, watch.Trigger("up", "涨停", 1, "x", True), self.now, "2026-12-16")])
            self.assertEqual(len(w.flush(self.now, 0)), 1)         # 没有历史数据也能出卡片

    def test_missing_quote_backs_off_and_shows_error(self):
        w = self.watcher(SH)
        self.now = dt.datetime(2026, 12, 19, 10, 0)                # 周六
        with mock.patch.object(market, "fetch_ticks", side_effect=net.FetchError("x")) as get:
            self.step(w)
            self.step(w)
            self.assertEqual(get.call_count, 1)
        self.assertIn("取不到", w.view(self.now)["error"])

    def hold(self, w, events, clock):
        """只取卡片标题。"""
        w.hold(events)
        return [c["header"]["title"]["content"] for c in w.flush(self.now, clock)]

    def test_market_driven_moves_share_one_card(self):
        codes = [SH, "sh601288", "sh601998"]
        w = self.watcher(*codes)
        self.assertEqual(self.hold(w, w.poll(self.now), 1000), [])
        w.state["fired"] = {c: ["2026-12-16", ["low"]] for c in codes}      # 新低另外单独提醒，这里不看
        self.price["sh000300"] = 97.5
        found = self.step(w, sh601857=96.9, sh601288=96.8)
        self.assertEqual(kinds(found), ["随大盘跌超 1.5 倍 ATR"] * 2)
        self.assertEqual(self.hold(w, found, 1060), [])
        found = self.step(w, sh601998=96.7)
        self.assertEqual(self.hold(w, found, 1120), [])
        self.assertEqual(self.hold(w, [], 1361), ["A 股｜3 只随大盘下跌"])
        found = self.step(w, sh601857=94.6)                                 # 大盘没动，它自己又跌了：单独发
        self.assertEqual(self.hold(w, found, 1400), ["sh601857 94.6｜跌超 2.5 倍 ATR"])
        self.price["sh000300"] = 95.5
        found = self.step(w, sh601288=94.7)
        self.assertEqual(self.hold(w, found, 1500), [])
        self.assertEqual(self.hold(w, [], 1900), [])                        # 两张之间至少隔 30 分钟
        self.assertEqual(self.hold(w, [], 1361 + 1800), ["A 股｜1 只随大盘下跌"])
        self.assertEqual(self.step(w), [])

    def test_own_move_replaces_waiting_market_move(self):
        w = self.watcher(SH)
        w.poll(self.now)
        w.state["fired"] = {SH: ["2026-12-16", ["low"]]}
        self.price["sh000300"] = 97.5
        self.assertEqual(self.hold(w, self.step(w, sh601857=96.9), 1000), [])
        self.price["sh000300"] = 100.0                                      # 大盘涨回来了，它没有
        self.assertEqual(self.hold(w, self.step(w), 1060), ["sh601857 96.9｜跌超 1.5 倍 ATR"])
        self.assertEqual(self.hold(w, self.step(w), 9999), [])

    def positions(self, w, **shares):
        for c, n in shares.items():
            w.book.edit(w.book.position_path, c, {"shares": n, "name": c})

    def test_small_positions(self):
        w = self.watcher()
        self.positions(w, sh601857=1000, sh601288=4, sh601998=4, usAAPL=1)  # 美股按汇率折算：1 股 ≈ 667 元，占 0.66%
        w.book.edit(w.book.watch_path, "sh601998", {"alerts": "all"})       # 自己写明要全部提醒
        w.book.edit(w.book.position_path, HK, {"name": "没填股数"})
        w.poll(self.now)
        self.assertEqual(w._small(), {"sh601288"})
        self.assertEqual({e["code"] for e in self.step(w, sh601288=103.2, sh601998=103.2)}, {"sh601998"})
        self.assertEqual(kinds(self.step(w, sh601288=105.2)), ["涨超 2.5 倍 ATR"])
        self.assertEqual({r["alerts"] for r in w.view(self.now)["rows"]}, {"all"})     # 网页上看不出哪些占比小

    def test_portfolio_move_once_and_never_recorded(self):
        feishu = mock.Mock(error="")
        w = self.watcher()
        self.positions(w, sh601857=300, sh601288=100, hk00700=9999)
        with mock.patch.object(C, "now", lambda: self.now):
            e = engine_mod.Engine(self.dir.name, feishu=feishu)
            self.addCleanup(e.stop)

            def sent(**price):
                self.now += dt.timedelta(minutes=1)
                self.price.update(price)
                feishu.push.reset_mock()
                e._watchlist()
                return [c for c in feishu.push.call_args[0][0] if "持仓今日" in c["header"]["title"]["content"]]
            self.assertEqual(sent(), [])
            self.assertEqual(sent(sh601857=97.5, hk00700=80.0), [])         # 合计 -1.9%，港股不算
            got = sent(sh601857=97.2)
            self.assertEqual([c["header"]["title"]["content"] for c in got], ["A 股持仓今日 -2.1%"])
            self.assertEqual(sent(sh601857=96.0), [])
            self.assertEqual(len(sent(sh601857=104.0)), 1)                  # 反方向再提醒一次
            text = json.dumps(got, ensure_ascii=False)
            for secret in ("300股", "840", "39160", "75"):                  # 股数、盈亏金额、占比
                self.assertNotIn(secret, text.replace("沪深300", ""))
            for x in (e.view(), e.events):
                self.assertNotIn("持仓", json.dumps(x, ensure_ascii=False))
            e.settings["notify"] = False
            e.watch.state["fired"].pop("合计")
            self.assertEqual(sent(), [])                                    # 关掉提醒时不发，也不攒着
            e.settings["notify"] = True
            self.assertEqual(sent(), [])

    def test_card_says_whether_there_is_news(self):
        w = self.watcher(SH, HK, "sh510300")
        self.extra["sh510300"] = {"type": "ETF"}
        w.poll(self.now)
        old = news.Notice(SH, dt.datetime(2026, 12, 15, 14, 0), "旧公告", "u")   # 上一交易日收盘前，市场已经知道
        new = news.Notice(SH, dt.datetime(2026, 12, 15, 18, 0), "控股股东减持[计划]", "https://x/1")
        self.notices = [old, new]
        self.assertIn("[控股股东减持［计划］](https://x/1)", w._news_text([SH], 0)[SH])
        self.assertNotIn("旧公告", w._news_text([SH], 0)[SH])
        self.assertEqual(w._news_text([HK, "sh510300"], 0), {HK: "上一交易日收盘以来没有查到公告"})
        with mock.patch.object(news, "fetch_notices", side_effect=lambda codes: ([], codes)) as get:
            w._news_text([SH], 500)
            self.assertFalse(get.called)                                    # 10 分钟内不重复查
            self.assertEqual(w._news_text([SH], 700), {SH: "公告暂时查不到"})
        w.hold([w._event(SH, SH, watch.Trigger("high", "创 20 日新高", 1, "x"), self.now, "2026-12-16")])
        self.assertIn("减持", json.dumps(w.flush(self.now, 2000), ensure_ascii=False))

    def test_brief_before_open(self):
        w = self.watcher(SH, HK, US)
        self.positions(w, sh601857=1000, sh601288=1)
        self.now = dt.datetime(2026, 12, 16, 8, 40)
        w.poll(self.now)
        titles = lambda cs: [c["header"]["title"]["content"] for c in cs]
        self.notices = [news.Notice(SH, dt.datetime(2026, 12, 15, 18, 0), "回购股份", "u1"),
                        news.Notice(SH, dt.datetime(2026, 12, 14, 18, 0), "太早的", "u0")]
        self.events = [news.Event(HK, "2026-12-21", "除息", "每股派 1 元")]
        self.assertEqual(w.brief(self.now, 0), [])
        self.now = dt.datetime(2026, 12, 16, 8, 45, 3)
        asked = []
        with mock.patch.object(news, "fetch_notices", side_effect=lambda codes: (asked.append(codes), (self.notices, []))[1]):
            got = w.brief(self.now, 0)
        self.assertEqual(asked, [[SH, HK]])                                 # 美股另发；占比小的不查
        self.assertEqual(titles(got), ["A 股和港股盘前｜公告和事件"])
        text = json.dumps(got, ensure_ascii=False)
        self.assertTrue("回购股份" in text and "12-21 周一" in text and "太早的" not in text)
        self.assertEqual(watch.Watcher(self.dir.name).state["brief"], {"A": "2026-12-16 08:45:03"})
        self.assertEqual(w.brief(self.now, 0), [])
        self.now = dt.datetime(2026, 12, 16, 21, 50)                        # 美股没有新公告，也没有临近的事件
        self.notices, self.events = [], []
        self.assertEqual(w.brief(self.now, 0), [])
        self.now = dt.datetime(2026, 12, 17, 8, 50)
        self.assertEqual(w.brief(self.now, 0), [])                          # 没有新内容不发
        self.now = dt.datetime(2026, 12, 18, 8, 50)                         # 周五提前说下周一的事
        self.events = [news.Event(HK, "2026-12-21", "除息")]
        self.assertEqual(len(w.brief(self.now, 0)), 1)

    def test_brief_retries_then_says_what_is_missing(self):
        w = self.watcher(SH)
        w.poll(self.now)
        with mock.patch.object(news, "fetch_events", lambda codes, a, b: ([], codes)):
            self.now = dt.datetime(2026, 12, 17, 8, 50)
            self.assertEqual(w.brief(self.now, 1000), [])
            self.now = dt.datetime(2026, 12, 17, 9, 16)
            self.assertEqual(w.brief(self.now, 1100), [])                   # 5 分钟后才再查
            self.assertIn("没有查全：sh601857", json.dumps(w.brief(self.now, 1300), ensure_ascii=False))

    def test_web_view_hides_positions(self):
        w = self.watcher(SH)
        w.book.edit(w.book.position_path, SH, {"shares": 4321, "cost": 87.65, "name": "中国石油"})
        w.poll(self.now)
        text = json.dumps(w.view(self.now), ensure_ascii=False)
        for secret in ("4321", "87.65", "held", "shares", "cost", "持仓"):
            self.assertNotIn(secret, text)
        self.assertEqual(w.view(self.now)["rows"][0]["atr"], 2.0)

    def test_engine_sends_cards_only_to_feishu(self):
        feishu = mock.Mock(error="")
        self.watcher(SH)
        with mock.patch.object(C, "now", lambda: self.now):
            e = engine_mod.Engine(self.dir.name, feishu=feishu)
            self.addCleanup(e.stop)
            e._watchlist()
            feishu.push.reset_mock()
            self.price[SH] = 103.2
            self.now += dt.timedelta(minutes=1)
            e._watchlist()
        sent = feishu.push.call_args[0][0]
        self.assertEqual([c["header"]["title"]["content"] for c in sent], ["sh601857 103.2｜涨超 1.5 倍 ATR，创 20 日新高"])
        self.assertFalse(feishu.batch.called)
        self.assertEqual({x["group"] for x in e.events}, {"watch"})


class CardTest(unittest.TestCase):
    def shot(self, code=SH, triggers=(), **item):
        t = tick(code, 97.0, name="*ST名称", at=dt.datetime(2026, 12, 16, 15, 0))
        base = [flat(code).volumes] * 4
        buckets = [("14:%02d" % m, 3.2) for m in range(0, 60, 5)]
        closes = [("2026-11-%02d" % (i % 30 + 1), 99.123 + i / 7) for i in range(40)]
        return cards.Shot(Item(code, "名称", "all", **item), t, 2.0, 101.0, 99.0, closes, flat(code), 1.4, buckets,
                          [cards.Mark(*x) for x in triggers], [], 1.5, 3.0) if base else None

    def test_size_limit_and_privacy(self):
        marks = [("atr/1.5/-1", "跌超 1.5 倍 ATR", -1, "x"), ("low", "创 20 日新低", -1, "x"), ("surge/-1", "放量急跌", -1, "x")]
        now = dt.datetime(2026, 12, 16, 15, 3)
        one = self.shot(US, marks, above=(98.0,), below=(96.0,), shares=4321.0, cost=95.55, held=True)
        many = [self.shot("sh60%04d" % i, marks, shares=4321.0, cost=95.55, held=True) for i in range(40)]
        one = one._replace(news=cards.notices([news.Notice(US, now, "很长的标题" * 20, "https://x/" + "a" * 60)] * 9))
        names = {"sh60%04d" % i: "某某股份" for i in range(40)}
        fresh = {c: [news.Notice(c, now, "很长的标题" * 20, "https://data.eastmoney.com/" + "a" * 60)] * 5 for c in names}
        events = [news.Event(c, "2026-12-18", "除息", "10派2.60元") for c in names]
        for c in (cards.brief("A 股和港股", now.date(), names, fresh, events, [], now), cards.brief("美股", now.date(), names, fresh, [], list(names.values()), now)):
            self.assertLess(len(json.dumps(c, ensure_ascii=False).encode("utf-8")), 20000)
        for c in (cards.single(one, now), cards.many(many, now), cards.summary("A 股", many, now), cards.tide("A 股", "沪深300", -0.02, many, now),
                  cards.total(-0.021, -0.01, many, 40, now)):
            text = json.dumps({"msg_type": "interactive", "card": c}, ensure_ascii=False)
            self.assertLess(len(text.encode("utf-8")), 20000)      # 飞书上限 20 KB
            self.assertNotIn("4321", text)                         # 群里不出现股数
            self.assertIn('"tag": "chart"', text)
        self.assertEqual(len([e for e in cards.single(one, now)["elements"] if e["tag"] == "chart"]), 3)
        self.assertEqual(cards.single(one, now)["header"]["template"], "green")

    def test_line_chart_includes_guides_and_last_point(self):
        c = cards.intraday(self.shot(triggers=[("atr/1.5/-1", "", -1, "")]))["chart_spec"]
        axis = c["axes"][0]
        self.assertTrue(axis["min"] < 97.0 and axis["max"] > 100.0)
        self.assertEqual([m["label"]["text"] for m in c["markLine"]], ["昨收 100.00", "−1.5 倍 ATR 97.00"])
        self.assertEqual(c["data"][0]["values"][-1]["t"], "15:00")
        self.assertLessEqual(len(c["data"][0]["values"]), 2 * cards.POINTS)


class BookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = mock.patch.object(market, "fetch_ticks", lambda codes: {c: tick(c, name="名" + c) for c in codes if c != "usZZZZZ"})
        p.start()
        self.addCleanup(p.stop)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(list(argv) + ["--data-dir", self.dir.name])
        return code, out.getvalue()

    def items(self):
        return Book(self.dir.name).items

    def test_command_line(self):
        self.assertEqual(self.run_cli("watch", "add", "601857", "700.hk", "--above", "110", "120")[0], 0)
        self.assertEqual(self.items()[HK], Item(HK, "名hk00700", "key", above=(110.0, 120.0)))
        self.run_cli("watch", "add", "601857", "--alerts", "all")
        self.assertEqual((self.items()[SH].above, self.items()[SH].alerts), ((110.0, 120.0), "all"))   # 没写的项不动
        self.run_cli("watch", "add", "601857", "--above")
        self.assertEqual(self.items()[SH].above, ())
        self.run_cli("watch", "remove", "601857")
        self.assertEqual(list(self.items()), [HK])
        for bad in (("add", "ZZZZZ"), ("add", "foo!"), ("add", "601857", "--below", "-1")):
            self.assertEqual(self.run_cli("watch", *bad)[0], 1)
        self.assertEqual(list(self.items()), [HK])

    def test_position_is_private_and_always_watched(self):
        self.run_cli("position", "set", "601857", "--shares", "1000", "--cost", "12.1")
        i = self.items()[SH]
        self.assertEqual((i.held, i.alerts, i.shares, i.cost), (True, "all", 1000.0, 12.1))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir.name, "positions.json")).st_mode), 0o600)

    def test_hot_reload_keeps_last_good_content(self):
        self.run_cli("watch", "add", "601857")
        b = Book(self.dir.name)
        self.assertFalse(b.reload())
        path = b.watch_path
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"items": [{"code": "700.hk"},]}')
        os.utime(path, ns=(1, 1))
        b.reload()
        self.assertEqual(list(b.items), [SH])
        self.assertIn("有错", b.error)
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"items": [{"code": "700.hk"}]}')
        os.utime(path, ns=(2, 2))
        self.assertTrue(b.reload())
        self.assertEqual((list(b.items), b.error), ([HK], ""))


if __name__ == "__main__":
    unittest.main()

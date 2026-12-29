"""v0.1 验收：用模拟时间和假数据源把整条链路跑一遍（不联网）。

场景：10:00 启动 -> 补抓上午的异动（只记录不提醒）-> 10:02 实时出现 1 分钟放量（提醒）
-> 10:03 成交明细出现重复规模（提醒）；指数启动时已在压力区上方（只记录），随后回落（提醒）。
"""
import datetime as dt
import tempfile
import unittest
from unittest import mock

from etfpulse import config as C
from etfpulse import engine as engine_mod
from etfpulse import flow
from etfpulse.flow import Bar
from etfpulse.levels import Series
from etfpulse.prints import Print
from etfpulse.quotes import Quote

from helpers import daily_rows, flat_day, trading_days

TODAY = dt.date(2026, 12, 16)
SPIKES = {}  # minute -> volume multiple for 510300 today


def fake_minutes(code, scale, count, now):
    out = {}
    if count > 100:
        for d in trading_days(TODAY - dt.timedelta(days=1), 20):
            one, five = flat_day()
            out[C.date_int(d)] = one if scale == 1 else five
    cutoff = C.sec(now - dt.timedelta(seconds=10)) // 60
    today = {}
    for m in range(571, cutoff + 1):
        if not C.grid(m, scale):
            continue
        k = SPIKES.get(m, 1) if code == "510300" else 1
        v = 1000.0 * scale * k
        today[m] = Bar(v, v * 12000)  # 放量时成交额足够大
    out[C.date_int(TODAY)] = today
    return out


class AcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.sent = []
        self.clock = dt.datetime(2026, 12, 16, 10, 0, 30)
        patches = [
            mock.patch.object(C, "now", lambda: self.clock),
            mock.patch.object(flow, "fetch_minutes", fake_minutes),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.e = engine_mod.Engine(self.dir.name, notifier=lambda ev: self.sent.extend(ev))
        self.addCleanup(self.e.stop)
        self.series = Series(daily_rows(130, 100, 0), "测试")
        self.e.histories = {"000300": self.series}

    def tearDown(self):
        self.dir.cleanup()

    def quotes(self, price, high):
        q = Quote("000300", "测试", self.clock - dt.timedelta(seconds=2), price, self.series.close,
                  self.series.close, high, self.series.close * 0.999)
        with mock.patch.object(engine_mod.quotes, "snapshot", lambda pool: {"000300": q}):
            self.e._quotes()

    def kinds(self, group=None):
        return [(e["kind"], e["review"], e["alert"]) for e in self.e.events if group is None or e["group"] == group]

    def test_full_day_replay(self):
        top = self.series.pressure[1]
        # 1) 启动：指数已经在压力区上方 -> 只记录
        self.quotes(top + 1, top + 1)
        self.assertEqual(self.kinds("index"), [("上破压力", True, False)])
        self.assertEqual(self.sent, [])

        # 2) 启动时补抓：9:50 有一次 6 倍放量 -> 复盘
        SPIKES.clear()
        SPIKES[590] = 6
        self.e._minutes(history=True)
        self.assertIn(("1分钟放量", True, False), self.kinds("etf"))
        self.assertEqual(self.sent, [])

        # 3) 10:02:14，10:02 那根 6 倍放量 -> 实时重点提醒
        self.clock = dt.datetime(2026, 12, 16, 10, 2, 14)
        SPIKES[602] = 6
        self.e._minutes(history=False)
        self.assertEqual([(e["code"], e["kind"]) for e in self.sent], [("510300", "1分钟放量")])
        self.assertIn("6.00 倍", self.sent[0]["detail"])

        # 4) 10:03 指数回落到压力区下方 -> 提醒
        self.clock = dt.datetime(2026, 12, 16, 10, 3, 0)
        self.quotes(top - 0.3, top + 1)
        self.assertEqual(self.sent[-1]["kind"], "回落至压力线下")

        # 5) 10:03:30 成交明细：3 段 400 万的主买 -> 重复规模，合计 1200 万 -> 提醒
        self.clock = dt.datetime(2026, 12, 16, 10, 3, 30)
        s = C.sec(self.clock)
        rows = [Print(s - 40 + i * 20, 4.0, 10000, 4e6, "B") for i in range(3)]
        with mock.patch.object(engine_mod.prints, "recent_prints",
                               lambda code, book, now: rows if code == "510300" else []):
            self.e._prints()
        self.assertEqual((self.sent[-1]["kind"], self.sent[-1]["side"]), ("重复规模", "偏买"))

        # 6) 界面数据完整
        view = self.e.view()
        row = [r for r in view["etfs"] if r["code"] == "510300"][0]
        self.assertTrue(row["ready"])
        self.assertEqual(len(view["indices"]), 22)
        self.assertTrue(all(e["time"].startswith("2026-12-16") for e in view["events"]))

        # 7) 重启后不重复记录
        again = engine_mod.Engine(self.dir.name, notifier=lambda ev: self.sent.extend(ev))
        self.addCleanup(again.stop)
        before = len(again.events)
        again._minutes(history=True)
        self.assertEqual(len(again.events), before)

    def test_notify_switch(self):
        self.e.set_notify(False)
        SPIKES.clear()
        self.e._minutes(history=True)
        self.clock = dt.datetime(2026, 12, 16, 10, 2, 14)
        SPIKES[602] = 6
        self.e._minutes(history=False)
        self.assertEqual(self.sent, [])
        self.assertTrue(any(e["alert"] for e in self.e.events))  # 仍然记为重点，只是不弹通知

    def test_no_notify_does_not_persist(self):
        self.e.set_notify(False, persist=False)
        self.assertFalse(self.e.view()["notify"])
        again = engine_mod.Engine(self.dir.name, notifier=lambda ev: None)
        self.addCleanup(again.stop)
        self.assertTrue(again.settings["notify"])
        self.assertTrue(again.view()["notify"])
        again.set_notify(False)
        third = engine_mod.Engine(self.dir.name, notifier=lambda ev: None)
        self.addCleanup(third.stop)
        self.assertFalse(third.view()["notify"])

    def test_prints_work_on_next_day(self):
        self.clock = dt.datetime(2026, 12, 16, 10, 3, 30)
        s = C.sec(self.clock)
        day1 = [Print(s - 40 + i * 20, 4.0, 10000, 4e6, "B") for i in range(3)]
        with mock.patch.object(engine_mod.prints, "recent_prints",
                               lambda code, book, now: day1 if code == "510300" else []):
            self.e._prints()
        self.assertEqual(len(self.e.events), 1)
        self.clock = dt.datetime(2026, 12, 17, 10, 3, 30)
        day2 = [Print(s - 40 + i * 20, 4.0, 10000, 4e6, "B") for i in range(3)]
        with mock.patch.object(engine_mod.prints, "recent_prints",
                               lambda code, book, now: day2 if code == "510300" else []):
            self.e._prints()
        self.assertEqual(len(self.e.events), 2)
        self.assertEqual(self.e.events[0]["time"][:10], "2026-12-17")
        self.assertEqual(self.e.events[0]["kind"], "重复规模")

    def test_quotes_error_and_updated_when_snapshot_fails(self):
        self.clock = dt.datetime(2026, 12, 16, 10, 0, 30)
        t = self.clock - dt.timedelta(seconds=2)
        full = {c: Quote(c, "测试", t, 100.0, 100.0, 100.0, 100.0, 100.0)
                for c in C.INDEX_CODES + C.ETF_CODES}
        with mock.patch.object(engine_mod.quotes, "snapshot", lambda pool: full):
            self.e._quotes()
        self.assertEqual(self.e.error, "")
        self.assertEqual(self.e.updated, "2026-12-16 10:00:30")
        self.clock = dt.datetime(2026, 12, 16, 10, 1, 30)
        with mock.patch.object(engine_mod.quotes, "snapshot", lambda pool: {}):
            self.e._quotes()
        self.assertEqual(self.e.error, "未获取到有效报价，请检查网络")
        self.assertEqual(self.e.updated, "2026-12-16 10:00:30")
        self.clock = dt.datetime(2026, 12, 16, 10, 2, 30)
        one = {"000300": Quote("000300", "测试", self.clock - dt.timedelta(seconds=2),
                               100.0, 100.0, 100.0, 100.0, 100.0)}
        with mock.patch.object(engine_mod.quotes, "snapshot", lambda pool: one):
            self.e._quotes()
        self.assertEqual(self.e.error, "部分报价缺失，正在重试")
        self.assertEqual(self.e.updated, "2026-12-16 10:02:30")


class CliTest(unittest.TestCase):
    def test_no_notify_flag_is_temporary(self):
        from etfpulse import cli
        calls = []

        class FakeEngine:
            def __init__(self, folder, **options):
                self.folder = folder

            def set_notify(self, on, persist=True):
                calls.append((on, persist))

            def start(self):
                pass

            def stop(self):
                pass

        class FakeServer:
            server_address = ("127.0.0.1", 8765)

            def serve_forever(self, poll_interval=0.5):
                pass

            def server_close(self):
                pass

        with mock.patch.object(engine_mod, "Engine", FakeEngine), \
                mock.patch("etfpulse.server.serve", lambda engine, port, host: FakeServer()):
            rc = cli.main(["--no-notify", "--no-browser", "--port", "0", "--data-dir", "/tmp/x"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [(False, False)])


if __name__ == "__main__":
    unittest.main()

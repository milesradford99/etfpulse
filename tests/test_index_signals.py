import datetime as dt
import tempfile
import unittest

from etfpulse.index_signals import IndexTracker
from etfpulse.levels import Series
from etfpulse.quotes import Quote

from helpers import daily_rows

T0 = dt.datetime(2026, 12, 16, 10, 0, 0)


class IndexSignalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.tracker = IndexTracker(self.dir.name)
        self.s = Series(daily_rows(130, 100, 0), "测试")  # 截至 2026-12-15

    def tearDown(self):
        self.dir.cleanup()

    def quote(self, sec, price, high=None, low=None):
        t = T0 + dt.timedelta(seconds=sec)
        return Quote("000300", "测试", t, price, self.s.close, self.s.close, high or max(price, self.s.close),
                     low or min(price, self.s.close)), t

    def kinds(self, sec, price, **kw):
        q, t = self.quote(sec, price, **kw)
        return [e["kind"] for e in self.tracker.observe(q, self.s, t)]

    def test_break_and_back(self):
        top = self.s.pressure[1]
        self.assertIn("上破压力", self.kinds(0, top + 0.5))
        self.assertEqual(self.kinds(10, top + 0.6), [])  # 同一天不重复
        self.assertIn("回落至压力线下", self.kinds(20, top - 0.2, high=top + 0.6))

    def test_seen_without_close_above(self):
        top = self.s.pressure[1]
        self.assertIn("曾上破后回落", self.kinds(0, top - 0.1, high=top + 0.3))

    def test_support(self):
        low = self.s.support[0]
        self.assertIn("跌破支撑", self.kinds(0, low - 0.5))
        self.assertIn("收回支撑线", self.kinds(10, low + 0.1, low=low - 0.5))

    def test_ma_cross_needs_two_quotes(self):
        self.s.ma20 = 100.2  # 昨收 100 在 MA20 下方
        self.assertNotIn("上穿MA20", self.kinds(0, 100.3))
        self.assertIn("上穿MA20", self.kinds(10, 100.35))

    def test_ignores_stale_or_mismatched(self):
        q, t = self.quote(0, self.s.pressure[1] + 1)
        self.assertEqual(self.tracker.observe(q, self.s, t + dt.timedelta(minutes=2)), [])
        q.prev = self.s.close * 1.1  # 日线和昨收对不上时暂停
        self.assertEqual(self.tracker.observe(q, self.s, t), [])

    def test_watch_zone_retest(self):
        self.s.watch = {"since": "2026-12-15", "side": "up", "zone": [99.0, 99.5]}
        self.assertIn("回踩前次突破区", self.kinds(0, 99.3))


if __name__ == "__main__":
    unittest.main()

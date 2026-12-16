"""用真实接口返回（截短）检验各数据源的解析。"""
import datetime as dt
import unittest

from etfpulse import daily, flow, intraday, prints, quotes

from helpers import fixture

NOW = dt.datetime(2026, 12, 16, 12, 6)


class QuoteParsers(unittest.TestCase):
    def test_sina(self):
        q = quotes.parse_sina(fixture("sina_hq.txt"))
        self.assertTrue({"000300", "510300"} <= set(q))
        self.assertAlmostEqual(q["000300"].price, 4003.6686)
        self.assertAlmostEqual(q["000300"].prev, 3991.326)
        self.assertEqual(q["510300"].source, "新浪财经")
        self.assertGreater(q["510300"].amount, q["510300"].volume * q["510300"].low - 2)

    def test_qq(self):
        q = quotes.parse_qq(fixture("qq_qt.txt"))
        self.assertIn("000985", q)  # 腾讯能补中证全指
        self.assertEqual(q["000300"].time, dt.datetime(2026, 12, 16, 12, 5))
        self.assertEqual(q["510300"].source, "腾讯行情")

    def test_rejects_wrong_name(self):
        text = fixture("sina_hq.txt").replace("沪深300,", "沪深300X,")
        self.assertNotIn("000300", quotes.parse_sina(text))

    def test_csi(self):
        q = quotes.parse_csi("930050", fixture("csi_oneday.json"))
        self.assertEqual(q.source, "中证指数")
        self.assertAlmostEqual(q.prev, 1570.18)
        with self.assertRaises(ValueError):
            quotes.parse_csi("000300", fixture("csi_oneday.json"))

    def test_merge_prefers_fresh(self):
        NOW = dt.datetime(2026, 12, 16, 10, 6)  # 盘中
        old = quotes.Quote("000300", "a", NOW - dt.timedelta(minutes=5), 10, 10, 10, 10, 10)
        new = quotes.Quote("000300", "b", NOW - dt.timedelta(seconds=2), 11, 10, 10, 11, 10)
        out = {}
        quotes.merge(out, old, NOW)
        quotes.merge(out, new, NOW)
        self.assertEqual(out["000300"].source, "b")
        future = quotes.Quote("000300", "c", NOW + dt.timedelta(minutes=1), 12, 10, 10, 12, 10)
        quotes.merge(out, future, NOW)
        self.assertEqual(out["000300"].source, "b")


class DailyParsers(unittest.TestCase):
    def test_qq_column_order(self):
        rows = daily.parse_qq("000300", fixture("qq_daily.json"))
        date, o, h, l, c, v = rows[0]
        self.assertTrue(float(h) >= max(float(o), float(c)) and float(l) <= min(float(o), float(c)))

    def test_sina(self):
        rows = daily.parse_sina(fixture("sina_daily.txt"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(rows[0][0]), 10)

    def test_csi(self):
        rows = daily.parse_csi("930050", fixture("csi_daily.json"))
        self.assertRegex(rows[-1][0], r"^\d{4}-\d\d-\d\d$")

    def test_end_date(self):
        self.assertEqual(daily.last_complete_day(dt.datetime(2026, 12, 16, 10, 0)), dt.date(2026, 12, 15))
        self.assertEqual(daily.last_complete_day(dt.datetime(2026, 12, 16, 15, 6)), dt.date(2026, 12, 16))


class MinuteParsers(unittest.TestCase):
    def test_sina_minutes_skip_unfinished(self):
        bars = flow.parse_minutes(fixture("sina_m1.txt"), 1, dt.datetime(2026, 12, 16, 11, 28, 5))
        minutes = sorted(bars[20261216])
        self.assertEqual(minutes[-1], 11 * 60 + 27)  # 11:28 那根还没走完 10 秒
        bar = bars[20261216][minutes[0]]
        self.assertGreater(bar.volume, 0)

    def test_intraday_qq(self):
        day = intraday.parse_qq("000300", fixture("qq_minute.json"), NOW)
        res = day.result("000300")
        self.assertEqual(res["rows"][0][0], "09:30")
        self.assertEqual(res["date"], "2026-12-16")


class DetailParsers(unittest.TestCase):
    def test_directory_and_page(self):
        starts = prints.parse_directory("sh510300", fixture("qq_detail_index.txt"), 20261216)
        self.assertGreater(len(starts), 30)
        rows = prints.parse_page("sh510300", fixture("qq_detail_page30.txt"), 30, starts[30])
        self.assertEqual(len(rows), prints.PAGE)
        self.assertTrue(all(a.time <= b.time for a, b in zip(rows, rows[1:])))

    def test_wrong_date(self):
        with self.assertRaises(ValueError):
            prints.parse_directory("sh510300", fixture("qq_detail_index.txt"), 20261215)


if __name__ == "__main__":
    unittest.main()

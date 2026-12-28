import datetime as dt
import tempfile
import unittest
from unittest import mock

from etfpulse import config as C
from etfpulse import flow
from etfpulse.flow import Bar, DayData, Samples

from helpers import flat_day, trading_days

TODAY = dt.date(2026, 12, 16)


def baseline_data(volume=1000.0, days=20):
    """20 天每分钟量都是 volume 的基准。"""
    s = Samples()
    one, five = {}, {}
    for d in trading_days(TODAY - dt.timedelta(days=1), days):
        one[C.date_int(d)], five[C.date_int(d)] = flat_day(volume)
    s.update(one, five, C.date_int(TODAY))
    return s.day_data()


class BaselineTest(unittest.TestCase):
    def test_confirmed_and_full(self):
        one, five = flat_day()
        self.assertTrue(flow.confirmed(one, five))
        self.assertTrue(flow.full(five))
        bad = dict(five)
        bad[600] = Bar(1, 1)
        self.assertFalse(flow.confirmed(one, bad))
        self.assertTrue(flow.full(bad))

    def test_median_and_min_samples(self):
        self.assertEqual(flow.median([1, 3, 2]), 2)
        self.assertEqual(flow.median([1, 2, 3, 4]), 2.5)
        data = baseline_data(days=4)
        self.assertIsNone(data)  # 少于 5 天不建基准

    def test_excludes_open_and_close_auction(self):
        data = baseline_data()
        self.assertNotIn(571, data.one_ref.ref)
        self.assertNotIn(898, data.one_ref.ref)
        self.assertIn(572, data.one_ref.ref)
        self.assertEqual(data.one_ref.n[600], 20)

    def test_samples_roundtrip(self):
        s = Samples()
        one, five = {}, {}
        for d in trading_days(TODAY - dt.timedelta(days=1), 25):
            one[C.date_int(d)], five[C.date_int(d)] = flat_day()
        s.update(one, five, C.date_int(TODAY))
        self.assertEqual(len(s.one), 20)  # 最多保留 20 天
        s2 = Samples.from_json(s.to_json())
        self.assertEqual(s2.one, s.one)
        self.assertEqual(s2.asof, s.asof)

    def test_five_from_ones(self):
        data = baseline_data()
        data.merge({m: Bar(100, 400) for m in range(596, 601)}, None)
        self.assertEqual(data.five[600], Bar(500, 2000))

    def test_latest_day_only_in_five_keeps_baseline(self):
        s = Samples()
        one, five = {}, {}
        days = trading_days(TODAY - dt.timedelta(days=1), 8)
        for d in days:
            one[C.date_int(d)], five[C.date_int(d)] = flat_day()
        last = C.date_int(days[-1])
        broken = dict(one[last])
        broken[600] = Bar(broken[600].volume + 1, broken[600].amount)
        one[last] = broken
        s.update(one, five, C.date_int(TODAY))
        self.assertNotIn(last, s.one)
        self.assertIn(last, s.five)
        data = s.day_data()
        self.assertIsNotNone(data)
        self.assertEqual(data.one_ref.n[600], 7)
        self.assertEqual(data.five_ref.n[600], 8)


class MinuteFlowTest(unittest.TestCase):
    def test_one_minute_history_accumulates_to_twenty_days(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        mf = flow.MinuteFlow(folder.name)
        calls = []
        start = dt.datetime(2026, 12, 16, 10, 0)
        later = [d for d in trading_days(start.date() + dt.timedelta(days=20), 20) if d > start.date()][:12]

        def fake_fetch(code, scale, count, now):
            calls.append((scale, count))
            days = 8 if scale == 1 else 20  # 模拟新浪 1 分钟线一次只能取约 8 天
            out = {}
            for d in trading_days(now.date() - dt.timedelta(days=1), days):
                one, five = flat_day()
                out[C.date_int(d)] = one if scale == 1 else five
            return out

        with mock.patch.object(flow, "fetch_minutes", fake_fetch):
            data = mf.load("510300", start)
            self.assertIsNotNone(data)
            self.assertLessEqual(data.one_ref.n[600], 8)
            self.assertEqual(data.five_ref.n[600], 20)
            for day in later:
                data = mf.load("510300", dt.datetime.combine(day, dt.time(10, 0)))
                self.assertIsNotNone(data)
            self.assertEqual(data.one_ref.n[600], 20)
            self.assertEqual(flow.HISTORY_BARS, 1970)  # 新浪接口上限，再大返回 null
            self.assertTrue(all(n <= 1970 for _, n in calls))


class SignalTest(unittest.TestCase):
    def setUp(self):
        self.data = {c: baseline_data() for c in ("510300", "510310", "510500")}

    def put(self, code, minute, volume, price=4.0):
        self.data[code].merge({minute: Bar(volume, volume * price)}, None)

    def test_one_minute_thresholds(self):
        self.put("510300", 600, 3000, 4000)   # 3 倍，成交额 1200 万
        self.put("510310", 600, 2900, 4000)   # 2.9 倍，不够
        sig = flow.detect_minutes(self.data, 600, 600)
        one = [s for s in sig if s.kind == "1分钟放量"]
        self.assertEqual([s.code for s in one], ["510300"])
        self.assertFalse(one[0].urgent)
        self.put("510300", 601, 5000, 10000)  # 5 倍，5000 万 -> 重点
        sig = flow.detect_minutes(self.data, 601, 601)
        self.assertTrue([s for s in sig if s.kind == "1分钟放量"][0].urgent)

    def test_small_amount_ignored(self):
        self.put("510300", 600, 10000, 0.5)  # 10 倍但只有 5000 元
        self.assertEqual(flow.detect_minutes(self.data, 600, 600), [])

    def test_sync(self):
        for c in self.data:
            self.put(c, 610, 2500, 8000)  # 各 2.5 倍、2000 万，合计 6000 万
        sig = flow.detect_minutes(self.data, 610, 610)
        sync = [s for s in sig if s.code == "组合"]
        self.assertEqual(len(sync), 1)
        self.assertEqual(sync[0].kind, "跨指数同步")  # 沪深300 + 中证500
        self.assertFalse(sync[0].urgent)

    def test_five_minute(self):
        self.data["510300"].merge(None, {615: Bar(12500, 12500 * 2400)})  # 2.5 倍、3000 万
        sig = flow.detect_minutes(self.data, 615, 615)
        self.assertEqual([s.kind for s in sig], ["5分钟放量"])

    def test_record_dedupe_and_review(self):
        now = dt.datetime(2026, 12, 16, 10, 0, 30)
        seen = {}
        sig = [flow.Signal(600 * 60, "510300", "1分钟放量", "", 6e7, "x", True),
               flow.Signal(602 * 60, "510300", "1分钟放量", "", 6e7, "x", True)]
        ev = flow.record(TODAY, seen, 34200, sig, False, now)
        self.assertEqual(len(ev), 1)  # 5 分钟内只记一次
        self.assertTrue(ev[0]["alert"] and not ev[0]["review"])
        self.assertEqual(ev[0]["time"], "2026-12-16 10:00:00")
        late = flow.record(TODAY, {}, 34200, sig[:1], False, now + dt.timedelta(minutes=5))
        self.assertTrue(late[0]["review"] and not late[0]["alert"])
        backfill = flow.record(TODAY, {}, 34200, sig[:1], True, now)
        self.assertTrue(backfill[0]["review"])

    def test_score(self):
        self.put("510300", 600, 3000, 4000)
        now = dt.datetime(2026, 12, 16, 10, 0, 20)
        sc = flow.score(TODAY, self.data["510300"], 1, now)
        self.assertEqual(sc["ratio1"], 3.0)
        self.assertEqual(sc["minuteTime"], "2026-12-16 10:00")
        stale = flow.score(TODAY, self.data["510300"], 1, now + dt.timedelta(minutes=5))
        self.assertIsNone(stale["ratio1"])


if __name__ == "__main__":
    unittest.main()

import unittest

from etfpulse import levels
from etfpulse.levels import Series

from helpers import daily_rows


class LevelsTest(unittest.TestCase):
    def test_moving_averages(self):
        s = Series(daily_rows(130, 100, 1), "测试")
        closes = [r[4] for r in s.rows]
        self.assertAlmostEqual(s.ma20, round(sum(closes[-20:]) / 20, 4))
        self.assertAlmostEqual(s.ma60, round(sum(closes[-60:]) / 60, 4))
        self.assertEqual(s.previous, closes[-2])

    def test_zones_bracket_close(self):
        for step in (1, -1, 0):
            s = Series(daily_rows(130, 200, step), "测试")
            self.assertLessEqual(s.support[0], s.support[1])
            self.assertLessEqual(s.pressure[0], s.pressure[1])
            self.assertLess(s.support[1], s.close)
            self.assertGreater(s.pressure[0], s.close)

    def test_band_picks_nearest_cluster(self):
        # 两组候选：近的一簇（101.0/101.1）和远的一个（110），近的一簇得分更高
        cands = [(101.0, 2.0), (101.1, 1.4), (110.0, 2.0), (95.0, 2.0)]
        self.assertEqual(levels.band(cands, 100.0, 2.0, 1), [101.0, 101.1])
        self.assertEqual(levels.band(cands, 100.0, 2.0, -1), [94.95, 95.05])  # 单点放宽 ±0.025×ATR

    def test_band_default_without_candidates(self):
        self.assertEqual(levels.band([], 100.0, 2.0, 1), [101.39, 101.49])

    def test_atr_floor(self):
        flat = [100.0] * 20
        self.assertAlmostEqual(levels.atr14(flat, flat, flat), 0.3)

    def test_relative_volume(self):
        rows = daily_rows(130)
        rows[-1][5] = 2000000
        self.assertAlmostEqual(Series(rows, "测试").relative_volume, 2.0)
        rows[-3][5] = None
        self.assertEqual(Series(rows, "测试").relative_volume, 0.0)

    def test_too_short(self):
        with self.assertRaises(ValueError):
            Series(daily_rows(60), "测试")

    def test_carry_breakout_watch(self):
        rows = daily_rows(130, 100, 0)
        prev = Series(rows[:-1], "测试")
        last = list(rows[-1])
        c = prev.pressure[1] + 1
        last[1:5] = [c, c * 1.01, c * 0.999, c]
        last[5] = 3000000  # 放量
        s = Series(rows[:-1] + [last], "测试")
        s.carry(prev)
        self.assertEqual(s.watch["side"], "up")
        self.assertEqual(s.watch["zone"], prev.pressure)
        # 缩量突破不记
        last[5] = 500000
        s = Series(rows[:-1] + [last], "测试")
        s.carry(prev)
        self.assertIsNone(s.watch)


if __name__ == "__main__":
    unittest.main()

import datetime as dt
import unittest

from etfpulse import prints
from etfpulse.prints import Print

T = 10 * 3600  # 10:00:00


class PrintSignalTest(unittest.TestCase):
    def test_repeated_size(self):
        rows = [Print(T + i * 20, 4.0, 5000, 2.0e6, "B") for i in range(3)]
        sig = prints.detect("510300", rows, 0)
        self.assertEqual([s.kind for s in sig], ["重复规模"])
        self.assertEqual(sig[0].side, "偏买")
        self.assertFalse(sig[0].urgent)  # 合计 600 万 < 1000 万

    def test_repeated_size_needs_similar(self):
        rows = [Print(T, 4.0, 5000, 2e6, "S"), Print(T + 20, 4.0, 6000, 2.4e6, "S"), Print(T + 40, 4.0, 5000, 2e6, "S")]
        self.assertEqual(prints.detect("510300", rows, 0), [])

    def test_fixed_rhythm(self):
        lots = [3000, 4100, 5200, 6300]
        rows = [Print(T + i * 30 + d, 4.0, lots[i], 2.5e6 + i, "S") for i, d in enumerate([0, 1, -1, 0])]
        sig = prints.detect("510300", rows, 0)
        self.assertIn("固定节奏", [s.kind for s in sig])
        self.assertEqual(sig[-1].side, "偏卖")
        self.assertTrue(sig[-1].urgent)  # 合计 1000 万

    def test_irregular_rhythm(self):
        rows = [Print(T + t, 4.0, 3000 + i * 1000, 2.5e6, "B") for i, t in enumerate([0, 10, 50, 60])]
        self.assertNotIn("固定节奏", [s.kind for s in prints.detect("510300", rows, 0)])

    def test_filters(self):
        small = [Print(T + i * 20, 4.0, 100, 4e5, "B") for i in range(5)]
        auction = [Print(53900 + i * 20, 4.0, 5000, 2e6, "B") for i in range(3)]
        neutral = [Print(T + i * 20, 4.0, 5000, 2e6, "M") for i in range(3)]
        for rows in (small, auction, neutral):
            self.assertEqual(prints.detect("510300", rows, 0), [])

    def test_seen_prints_not_reemitted(self):
        rows = [Print(T + i * 20, 4.0, 5000, 2.0e6, "B") for i in range(3)]
        self.assertEqual(prints.detect("510300", rows, rows[-1].time), [])


class RecentPrintsTest(unittest.TestCase):
    """用假的翻页数据检验抓取逻辑：只返回最近 270 秒，且跨页拼接。"""

    def fake(self, now_sec):
        pages = {0: [], 1: []}
        t = now_sec - 400
        for i in range(prints.PAGE + 20):
            pages[0 if i < prints.PAGE else 1].append((i, t + i * 3))

        def get(url):
            if "action=page" in url:
                spans = "|".join("%s~%s" % (_hms(v[0][1]), _hms(v[-1][1])) for v in pages.values())
                return 'v_detail_time_sh510300=[20261216,"%s"]' % spans
            p = int(url.rsplit("p=", 1)[1])
            body = "|".join("%d/%s/4.000/0.000/100/40000/B" % (i, _hms(t)) for i, t in pages[p])
            return 'v_detail_data_sh510300=[%d,"%s"]' % (p, body)
        return get, pages

    def test_window(self):
        now = dt.datetime(2026, 12, 16, 10, 30, 0)
        s = 10 * 3600 + 30 * 60
        get, pages = self.fake(s)
        last = pages[1][-1][1]
        now = now.replace(minute=(last // 60) % 60, second=last % 60)
        rows = prints.recent_prints("510300", prints.Book(), now, get)
        self.assertTrue(rows)
        self.assertTrue(all(prints_s(now) - 270 <= r.time <= prints_s(now) for r in rows))
        self.assertLess(rows[0].time, pages[1][0][1])  # 包含上一页的明细


class BookTest(unittest.TestCase):
    def test_roll_resets_previous_day(self):
        book = prints.Book()
        book.roll(20261216)
        book.last = 36000
        book.page = 3
        book.checked = 36000
        book.starts = [1, 2]
        book.tail = [Print(T, 4.0, 5000, 2e6, "B")]
        book.previous = list(book.tail)
        book.recent = list(book.tail)
        book.roll(20261216)
        self.assertEqual(book.last, 36000)  # 同一天不清空
        book.roll(20261217)
        self.assertEqual((book.date, book.last, book.page, book.checked), (20261217, 0, -1, -1))
        self.assertEqual((book.starts, book.tail, book.previous, book.recent), (None, [], [], []))


def _hms(t):
    return "%02d:%02d:%02d" % (t // 3600, t // 60 % 60, t % 60)


def prints_s(now):
    return now.hour * 3600 + now.minute * 60 + now.second


if __name__ == "__main__":
    unittest.main()
